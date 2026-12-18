# ##### BEGIN GPL LICENSE BLOCK #####
#
#  This program is free software; you can redistribute it and/or
#  modify it under the terms of the GNU General Public License
#  as published by the Free Software Foundation; either version 3
#  of the License, or (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# ##### END GPL LICENSE BLOCK #####

# (c) IT4Innovations, VSB-TUO

"""BRaaS-HPC render UI: panels, operators and property groups for job handling.

This module provides the "BRaaS-HPC" panel in the Render properties and everything
behind it:

* property groups describing a new job (``RAAS_PG_BlenderJobInfo``) and the jobs
  listed from the cluster (``RAAS_PG_SubmittedJobInfoExt``),
* the job submission pipeline (save/pack the .blend file, write ``job.info``,
  upload the input directory, submit to the scheduler over SSH),
* listing, cancelling and downloading results of jobs for SLURM and PBS clusters,
* window-manager status properties shown as a progress bar in the UI.

All classes whose name starts with ``RAAS`` are registered automatically, in the
order in which they are defined in this file (see ``_rna_classes``).
"""

import asyncio
import json
import logging
import os
import pathlib
import platform
import re
import shutil
import subprocess
import time
import traceback
import webbrowser
from datetime import datetime
from pathlib import Path

import bpy
from bpy.types import Operator, PropertyGroup, Panel
from bpy.props import StringProperty, EnumProperty, IntProperty

from . import async_loop
from . import raas_server
from . import raas_pref
from . import raas_jobs
from . import raas_config
from . import raas_connection

log = logging.getLogger(__name__)


def redraw(self, context):
    """Property update callback: redraws the area showing the property."""
    if context.area is None:
        return
    context.area.tag_redraw()


#############################################################################
# Panels and mixins
#############################################################################

class RaasButtonsPanel:
    """Mixin placing panels into the Render tab of the Properties editor.

    The panels are shown for Cycles and for the BRaaS-HPC render engine.
    """
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = "render"

    @classmethod
    def poll(cls, context):
        return context.engine == 'CYCLES' or context.engine == 'BRAAS_HPC'


# Root "BRaaS-HPC" panel: shows the add-on status, transfer progress with an abort
# button, and warnings when the preferences or dependencies are incomplete.
class RAAS_PT_simplify(RaasButtonsPanel, Panel):
    bl_label = "BRaaS-HPC"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        box = layout.box()

        row = box.row(align=True)
        row.enabled = False
        row.prop(context.window_manager, 'raas_status', text='Status')

        # The progress bar is only active while an operation is running.
        raas_status = context.window_manager.raas_status

        row = box.row(align=True)
        row.enabled = raas_status not in {'IDLE', 'ERROR', 'DONE'}

        row.prop(context.window_manager, 'raas_progress',
                 text=context.window_manager.raas_status_txt)
        row.operator(RAAS_OT_abort.bl_idname, text='', icon='CANCEL')

        # Validate the preferences of the selected cluster preset.
        pref = raas_pref.preferences()

        if context.scene.raas_cluster_presets_index > -1 and len(pref.cluster_presets) > 0:
            preset = pref.cluster_presets[context.scene.raas_cluster_presets_index]

            if preset.raas_ssh_library == 'ASYNCSSH' or preset.raas_ssh_library == 'PARAMIKO':
                # SSH libraries additionally require a user name.
                if len(preset.raas_da_username) == 0 \
                        or not pref.raas_scripts_installed \
                        or not pref.raas_blender_installed \
                        or len(pref.cluster_presets) < 1:
                    box.label(text='BRaaS-HPC is not set in preferences', icon='ERROR')
            else:
                if len(pref.cluster_presets) < 1 or not pref.raas_scripts_installed or not pref.raas_blender_installed:
                    box.label(text='BRaaS-HPC is not set in preferences', icon='ERROR')

        if not pref.dependencies_installed:
            box.label(text='Dependencies are not installed', icon='ERROR')


class AuthenticatedRaasOperatorMixin:
    """Checks the selected cluster preset, to be used at the start of async_execute().

    Sets ``self.token`` (the session code passed to the job functions) and returns
    True when the preset settings are valid; returns False otherwise. With direct
    SSH access there is no server-side session, so the token is the constant
    ``'direct'``.
    """

    async def authenticate(self, context) -> bool:
        addon_prefs = raas_pref.preferences()
        if context.scene.raas_cluster_presets_index > -1 and len(addon_prefs.cluster_presets) > 0:
            preset = addon_prefs.cluster_presets[context.scene.raas_cluster_presets_index]
            if not addon_prefs.check_valid_settings(preset):
                return False

        self.token = 'direct'
        return True


#############################################################################
# Job management: enums and property groups
#############################################################################

# Job/task states; the numeric values are bit flags mirroring the original
# HEAppE JobState enumeration.
JobStateExt_items = [
    ("CONFIGURING", "Configuring", "", 1),
    ("SUBMITTED", "Submitted", "", 2),
    ("QUEUED", "Queued", "", 4),
    ("RUNNING", "Running", "", 8),
    ("FINISHED", "Finished", "", 16),
    ("FAILED", "Failed", "", 32),
    ("CANCELED", "Canceled", "", 64),
]

JobPriorityExt_items = [
    ("CONFIGURING", "Configuring", "", 0),
    ("VERYLOW", "VeryLow", "", 1),
    ("LOW", "Low", "", 2),
    ("BELOWAVERAGE", "BelowAverage", "", 3),
    ("AVERAGE", "Average", "", 4),
    ("ABOVEAVERAGE", "AboveAverage", "", 5),
    ("HIGH", "High", "", 6),
    ("VERYHIGH", "VeryHigh", "", 7),
    ("CRITICAL", "Critical", "", 8),
]

TaskStateExt_items = [
    ("CONFIGURING", "Configuring", "", 1),
    ("SUBMITTED", "Submitted", "", 2),
    ("QUEUED", "Queued", "", 4),
    ("RUNNING", "Running", "", 8),
    ("FINISHED", "Finished", "", 16),
    ("FAILED", "Failed", "", 32),
    ("CANCELED", "Canceled", "", 64),
]

RenderType_items = [
    ("IMAGE", "Image", ""),
    ("ANIMATION", "Animation", ""),
]

# How the input data is provided:
#   DEFAULT - the currently open file is saved with all external data packed into it,
#   OTHER   - a whole local directory (with dependencies) is uploaded,
#   BLEND   - a single selected .blend file is uploaded.
FileType_items = [
    ("DEFAULT", "Packed .blend file", "Libraries packed into a single .blend file"),
    ("OTHER", "Sources in directory", "Select a .blend file together with directory with dependencies."),
    ("BLEND", "Source in .blend file", "Select a .blend file."),
]


def get_blendfile_frame_range(blend_path):
    """
        Reads frame_start/frame_end of the active scene of a .blend file on disk,
        without opening it in Blender (used for the OTHER/BLEND file types, where
        the file selected for rendering is not the currently open scene).
    """
    # Imported lazily: blender_asset_tracer is an optional dependency installed
    # from the add-on preferences.
    from blender_asset_tracer import blendfile

    def first_scene(bf):
        scenes = bf.find_blocks_from_code(b'SC')
        if not scenes:
            raise RuntimeError("No Scene block found in blend file")
        return scenes[0]

    def active_scene_from_file_global(bf):
        globals_ = bf.find_blocks_from_code(b'GLOB')
        if not globals_:
            return None

        # FileGlobal.curscene is Blender's saved current scene pointer. It is the
        # stable way to identify the active scene in a foreign .blend file.
        return globals_[0].get_pointer(b'curscene', default=None)

    bf = blendfile.open_cached(Path(blend_path))
    active_scene = active_scene_from_file_global(bf) or first_scene(bf)

    return int(active_scene[b'r', b'sfra']), int(active_scene[b'r', b'efra'])


def update_blendjob_frame_range(context):
    """
        Synchronizes RAAS_PG_BlenderJobInfo.frame_start/frame_end based on frame_auto_detect
        and file_type:
          - frame_auto_detect == False: manual values are kept untouched.
          - frame_auto_detect == True and file_type == DEFAULT: use the current scene's
            frame_start/frame_end (the open file is the one that gets rendered).
          - frame_auto_detect == True and file_type in (OTHER, BLEND): read frame_start/
            frame_end from the selected .blend file on disk.
        Called whenever frame_auto_detect, file_type, blendfile_dir or blendfile_file change.
    """
    job_info = context.scene.raas_blender_job_info_new

    if not job_info.frame_auto_detect:
        return

    if job_info.file_type == 'DEFAULT':
        job_info.frame_start = context.scene.frame_start
        job_info.frame_end = context.scene.frame_end
        return

    try:
        blend_path = raas_connection.get_blendfile_fullpath(context)
        if os.path.exists(blend_path):
            frame_start, frame_end = get_blendfile_frame_range(blend_path)
            job_info.frame_start = frame_start
            job_info.frame_end = frame_end
    except Exception:
        # Unreadable/foreign file: keep the previous values.
        pass


def set_blendfile_dir(self, context):
    """Update callback of ``blendfile_dir``: picks the first .blend file in the directory."""
    try:
        for file in os.listdir(bpy.path.abspath(self.blendfile_dir)):
            if file.endswith(".blend"):
                self.blendfile = file
                break
    except:
        pass

    update_blendjob_frame_range(context)
    update_blendjob_project_name(context)
    return None


def set_blendfile_file(self, context):
    """Update callback of ``blendfile_file``: splits the path into ``blendfile_dir`` and ``blendfile``."""
    try:
        path = Path(bpy.path.abspath(self.blendfile_file))
        self.blendfile_dir = str(path.parent)
        self.blendfile = path.name
    except:
        pass

    update_blendjob_frame_range(context)
    update_blendjob_project_name(context)
    return None


def update_frame_auto_detect(self, context):
    """Update callback of ``frame_auto_detect``."""
    update_blendjob_frame_range(context)
    return None


def sanitize_project_name(name):
    """Returns a project name that is safe in remote paths and shell commands.

    The project name becomes part of the job directory name on the cluster and
    of the scheduler commands, so only letters (including non-ASCII ones),
    digits, '_' and '-' are kept; every other character is replaced by '_'.
    """
    return re.sub(r'[^\w-]', '_', name).strip('_')


def update_blendjob_project_name(context):
    """
        Synchronizes RAAS_PG_BlenderJobInfo.job_project based on job_project_auto and
        file_type:
          - job_project_auto == False: manual value is kept untouched.
          - job_project_auto == True: derive the name from the stem of the blend file that
            will be rendered (the currently open file for DEFAULT, the selected file
            otherwise).
        Called whenever job_project_auto, file_type, blendfile_dir or blendfile_file change.
    """
    job_info = context.scene.raas_blender_job_info_new

    if not job_info.job_project_auto:
        return

    if job_info.file_type == 'DEFAULT':
        blend_path = context.blend_data.filepath
    else:
        blend_path = raas_connection.get_blendfile_fullpath(context)

    if not blend_path:
        return

    # The project name becomes part of remote directory/file names, so replace
    # characters that are unsafe in paths or shell commands.
    job_project = Path(blend_path).stem
    job_info.job_project = sanitize_project_name(job_project)


def update_job_project_auto(self, context):
    """Update callback of ``job_project_auto``."""
    update_blendjob_project_name(context)
    return None


def update_file_type(self, context):
    """Update callback of ``file_type``."""
    update_blendjob_frame_range(context)
    update_blendjob_project_name(context)
    return None


def clear_jobs_list(self, context):
    """
        Clears raas_list_jobs (update callback of ``cluster_type``: the listed jobs
        belong to the previously selected cluster).
    """

    context.scene.raas_list_jobs.clear()
    return None


# Settings of the job that is about to be submitted (Scene.raas_blender_job_info_new).
# Serialized to job.info on submission; property names are also used by raas_jobs.
class RAAS_PG_BlenderJobInfo(PropertyGroup):

    job_name : bpy.props.StringProperty(name="JobName") # type: ignore
    job_email : bpy.props.StringProperty(name="Email") # type: ignore
    job_project : bpy.props.StringProperty(name="Project Name",maxlen=50) # type: ignore
    job_project_auto : bpy.props.BoolProperty(name="Project Name Auto",default=True, update=update_job_project_auto) # type: ignore
    job_walltime : bpy.props.IntProperty(name="Walltime [minutes]",default=30,min=1,max=2880)# type: ignore
    job_walltime_pre : bpy.props.IntProperty(name="Walltime Preprocessing [minutes]",default=10,min=1,max=2880) # type: ignore
    job_walltime_post : bpy.props.IntProperty(name="Walltime Postprocessing [minutes]",default=10,min=1,max=2880) # type: ignore
    chunk_size : bpy.props.IntProperty(name="Chunk Size",description="Number of frames rendered by a single job/node. The number of jobs/nodes is derived automatically from the frame range.",default=10,min=1,max=10000)  # type: ignore
    job_arrays : bpy.props.StringProperty(name="Job arrays", default='')  # type: ignore

    # Cluster, queue and allocation are copied from the selected cluster preset
    # by update_job_info_preset().
    job_type : bpy.props.EnumProperty(items=raas_config.JobQueue_items,name="Type of Job (resources)")  # type: ignore
    job_remote_dir : bpy.props.StringProperty(name="Remote directory", options={'TEXTEDIT_UPDATE'})  # type: ignore
    job_allocation : bpy.props.StringProperty(name="Allocation project name") # type: ignore
    job_partition : bpy.props.StringProperty(name="Queue/Partition name")  # type: ignore

    frame_start : bpy.props.IntProperty(name="FrameStart") # type: ignore
    frame_end : bpy.props.IntProperty(name="FrameEnd") # type: ignore
    frame_current : bpy.props.IntProperty(name="FrameCurrent") # type: ignore
    frame_auto_detect : bpy.props.BoolProperty(name="FrameAutoDetect",default=True, update=update_frame_auto_detect) # type: ignore

    render_type : bpy.props.EnumProperty(items=RenderType_items,name="Type") # type: ignore
    cluster_type : bpy.props.EnumProperty(items=raas_config.Cluster_items,name="Cluster", update=clear_jobs_list) # type: ignore
    file_type : bpy.props.EnumProperty(items=FileType_items,name="File", update=update_file_type) # type: ignore
    blendfile_dir : bpy.props.StringProperty(name="Dir", subtype='DIR_PATH', update=set_blendfile_dir) # type: ignore
    blendfile : bpy.props.StringProperty(name="Blend", default='') # type: ignore
    blendfile_file : bpy.props.StringProperty(name="File", subtype='FILE_PATH', update=set_blendfile_file) # type: ignore


class RAAS_PG_SubmittedTaskInfoExt(PropertyGroup):
    Id : bpy.props.IntProperty(name="Id") # type: ignore
    Name : bpy.props.StringProperty(name="Name") # type: ignore


# One row of the job list (Scene.raas_list_jobs), filled from the *.job files on the
# cluster; also used for the last submitted job (Scene.raas_submitted_job_info_ext_new).
class RAAS_PG_SubmittedJobInfoExt(PropertyGroup):
    Id : bpy.props.IntProperty(name="Id") # type: ignore
    Name : bpy.props.StringProperty(name="Name") # type: ignore
    State : bpy.props.EnumProperty(items=JobStateExt_items,name="State") # type: ignore
    Priority : bpy.props.EnumProperty(items=JobPriorityExt_items,name="Priority",default='AVERAGE') # type: ignore
    Project : bpy.props.StringProperty(name="Project Name") # type: ignore
    CreationTime : bpy.props.StringProperty(name="Creation Time") # type: ignore
    SubmitTime : bpy.props.StringProperty(name="Submit Time") # type: ignore
    StartTime : bpy.props.StringProperty(name="Start Time") # type: ignore
    EndTime : bpy.props.StringProperty(name="End Time") # type: ignore
    TotalAllocatedTime : bpy.props.FloatProperty(name="totalAllocatedTime") # type: ignore
    AllParameters : bpy.props.StringProperty(name="allParameters") # type: ignore
    Tasks: bpy.props.StringProperty(name="Tasks") # type: ignore
    ClusterName: bpy.props.StringProperty(name="Cluster Name") # type: ignore

    # Settings the job was submitted with (contents of job.info), stored as a JSON string.
    blender_job_info_json : bpy.props.StringProperty(name="Blender Job Info JSON") # type: ignore


# UI list of submitted jobs: Id | Project | Cluster | State.
class RAAS_UL_SubmittedJobInfoExt(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        layout.label(text=('%d' % item.Id))
        layout.label(text=item.Project)

        cluster_name = ''
        if item.ClusterName in raas_config.Cluster_items_dict:
            cluster_name = raas_config.Cluster_items_dict[item.ClusterName]
        layout.label(text=cluster_name)

        if item.State != 'CONFIGURING':
            layout.label(text=item.State)
        else:
            layout.label(text='')

    def filter_items(self, context, data, propname):
        """Filter and order items in the list."""

        ordered = []

        items = getattr(data, propname)

        helpers = bpy.types.UI_UL_list
        filtered = helpers.filter_items_by_name(self.filter_name,
                                                self.bitflag_filter_item,
                                                items, "Name", reverse=False)

        return filtered, ordered


# Dialog asking for the SSH password and 2FA code; invoked by raas_connection when
# a new SSH session has to be established. Creates the session on confirm.
class RAAS_PASSWORD_OT_input(bpy.types.Operator):
    bl_idname = "wm.raas_password_input"
    bl_label = "Enter Password"

    password: bpy.props.StringProperty(
        name="Password",
        description="Enter your password",
        subtype='PASSWORD',  # masks the input in the UI
        options={'SKIP_SAVE'},  # never offered again as the last used value
    ) # type: ignore

    password_2fa: bpy.props.StringProperty(
        name="2FA Code",
        description="Enter your 2FA code",
        subtype='PASSWORD',  # masks the input in the UI
        options={'SKIP_SAVE'},  # never offered again as the last used value
    ) # type: ignore

    # Read-only display of the target server (filled in draw()).
    server: bpy.props.StringProperty(
        name="Server"
    ) # type: ignore

    def draw(self, context):
        layout = self.layout

        box = layout

        # Display server name
        session = context.scene.raas_session
        if session and session.server:
            self.server = session.server

            box1 = box.split(**raas_pref.factor(0.25), align=True)
            box1.label(text='Server:')
            box1_row = box1.row(align=True)
            box1_row.enabled = False
            box1_row.prop(self, 'server', text='')

        # Clusters whose password is a one-time passcode (Polaris/Aurora: MobilePASS+)
        otp_name = raas_config.one_time_password_for_server(session.server) if session else None
        if otp_name:
            box.label(text='%s (the password, a new one at every login):' % otp_name)
            box.prop(self, 'password', text='')
            return

        # Password login: the password. Key login: the passphrase of the key, only when it is
        # encrypted and the passphrase is not known yet (preset or entered before)
        if not session or session.use_password or not session.check_password():
            box1 = box.split(**raas_pref.factor(0.25), align=True)
            box1.label(text='Password:' if not session or session.use_password else 'Key Passphrase:')
            box1_row = box1.row(align=True)
            box1_row.prop(self, 'password', text='')

        # Clusters with a mandatory one-time code name it (e.g. JUPITER: "JSC TOTP Verification code")
        code_name = raas_config.two_factor_prompt_for_server(session.server) if session else None
        if code_name:
            box.label(text='%s (required):' % code_name)
            box.prop(self, 'password_2fa', text='')
        else:
            box2 = box.split(**raas_pref.factor(0.25), align=True)
            box2.label(text='2FA Code:')
            box2_row = box2.row(align=True)
            box2_row.prop(self, 'password_2fa', text='')

    def execute(self, context):
        session = context.scene.raas_session
        client_type = session.ssh_client_type

        # An empty field keeps the password / key passphrase of the preset (None), it must not
        # replace it: an encrypted key could not be loaded then
        password = self.password or None

        try:
            if client_type == 'PARAMIKO':
                session.paramiko_create_session(password, self.password_2fa)
            elif client_type == 'ASYNCSSH':
                # execute() runs from the UI, while the add-on event loop is idle:
                # run the connection coroutine on it (never block a running loop).
                raas_connection.run_coroutine_sync(
                    lambda: session.asyncssh_create_session(password, self.password_2fa))
        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}

        # Keep the secret in memory for reconnecting in this Blender session.
        session.remember_secret(self.password)
        self.report({'INFO'}, "Connected to %s, repeat the action" % session.server)

        return {'FINISHED'}

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)


#############################################################################
# Operators: download results, dashboards
#############################################################################

# Downloads the out/, log/ and job/ directories of the selected job from the cluster
# into the local job storage directory.
class RAAS_OT_download_files(
                        async_loop.AsyncModalOperatorMixin,
                        AuthenticatedRaasOperatorMixin,
                        Operator):
    """download_files"""
    bl_idname = 'raas.download_files'
    bl_label = 'Download Files'

    log = logging.getLogger('%s.RAAS_OT_download_files' % __name__)

    async def async_execute(self, context):

        if not await self.authenticate(context):
            self.quit()
            return

        idx = context.scene.raas_list_jobs_index

        if idx != -1 and len(context.scene.raas_list_jobs) > 0:
            try:
                item = context.scene.raas_list_jobs[idx]

                # Start file transfer
                fileTransfer = await raas_connection.start_transfer_files(context, item.Id, self.token)

                # Download output files
                remote_storage_out = raas_connection.convert_path_to_linux(item.Name) + '/out'
                local_storage_out = raas_connection.get_job_local_storage(item.Name)

                await raas_connection.transfer_files_from_cluster(context, fileTransfer, remote_storage_out, str(local_storage_out), item.Id, self.token)

                # Download log files
                remote_storage_log = raas_connection.convert_path_to_linux(item.Name) + '/log'
                local_storage_log = raas_connection.get_job_local_storage(item.Name)

                await raas_connection.transfer_files_from_cluster(context, fileTransfer, remote_storage_log, str(local_storage_log), item.Id, self.token)

                # Download job info files
                remote_storage_job = raas_connection.convert_path_to_linux(item.Name) + '/job'
                local_storage_job = raas_connection.get_job_local_storage(item.Name)

                await raas_connection.transfer_files_from_cluster(context, fileTransfer, remote_storage_job, str(local_storage_job), item.Id, self.token)

                # End file transfer
                await raas_connection.end_transfer_files(context, fileTransfer, item.Id, self.token)

            except Exception as e:
                traceback.print_exc()

                self.report({'ERROR'}, "Problem with downloading files: %s: %s" % (e.__class__, e))
                context.window_manager.raas_status = "ERROR"
                context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

        self.quit()


# Opens the IT4I dashboard of the Barbora cluster in a web browser.
class RAAS_OT_dash_barbora(
                        async_loop.AsyncModalOperatorMixin,
                        AuthenticatedRaasOperatorMixin,
                        Operator):
    """dash_barbora"""
    bl_idname = 'raas.dash_barbora'
    bl_label = 'Dashboard of the Barbora cluster'

    async def async_execute(self, context):
        webbrowser.open('https://extranet.it4i.cz/dash/barbora', new=2)

        self.quit()


# Opens the IT4I dashboard of the Karolina cluster in a web browser.
class RAAS_OT_dash_karolina(
                        async_loop.AsyncModalOperatorMixin,
                        AuthenticatedRaasOperatorMixin,
                        Operator):
    """dash_karolina"""
    bl_idname = 'raas.dash_karolina'
    bl_label = 'Dashboard of the Karolina cluster'

    async def async_execute(self, context):
        webbrowser.open('https://extranet.it4i.cz/dash/karolina', new=2)

        self.quit()


#############################################################################
# Job submission helpers
#############################################################################

async def submit_job_save_blendfile(context, outdir):
    """Save to a different file, specifically for Raas.

    We shouldn't overwrite the artist's file, so a copy named ``<name>.braas-hpc.blend``
    is written next to the original, with all external data packed into it. Render
    settings changed for the copy are restored afterwards.

    :param outdir: job input directory (currently unused, the copy is moved there by
        submit_job_bat_pack()).
    :returns: path of the saved copy.
    """

    render = context.scene.render

    # Remember settings we need to restore after saving.
    old_use_file_extension = render.use_file_extension
    old_use_overwrite = render.use_overwrite
    old_use_placeholder = render.use_placeholder

    # Feature switch: disable Cycles denoising in the submitted file.
    disable_denoiser = False
    if disable_denoiser:
        use_denoising = [layer.cycles.use_denoising
                         for layer in context.scene.view_layers]
    else:
        use_denoising = []

    try:
        # The file extension should be determined by the render settings, not necessarily
        # by the setttings in the output panel.
        render.use_file_extension = True

        # Rescheduling should not overwrite existing frames.
        render.use_overwrite = False
        render.use_placeholder = False

        if disable_denoiser:
            for layer in context.scene.view_layers:
                layer.cycles.use_denoising = False

        filepath = Path(context.blend_data.filepath).with_suffix('.braas-hpc.blend')

        # Step 1: First save the file
        bpy.ops.wm.save_as_mainfile(filepath=str(filepath),
                                    compress=True,
                                    copy=True)

        # Step 2: Pack all external files into the blend file
        bpy.ops.file.pack_all()

        # Step 3: Save again with packed files
        bpy.ops.wm.save_as_mainfile(filepath=str(filepath),
                                    compress=True,
                                    copy=True)
    finally:
        # Restore the settings we changed, even after an exception.
        render.use_file_extension = old_use_file_extension
        render.use_overwrite = old_use_overwrite
        render.use_placeholder = old_use_placeholder

        if disable_denoiser:
            for denoise, layer in zip(use_denoising, context.scene.view_layers):
                layer.cycles.use_denoising = denoise

    return filepath


async def submit_job_bat_pack(filepath, project, outdir):
    """Copies the packed blend file into the job input directory.

    Historically this BAT-packed the file and its dependencies; now the file is
    already self-contained (see submit_job_save_blendfile()), so it is just copied.

    :param filepath: the blend file to copy (the packed copy of the current file)
    :param project: project name (unused)
    :param outdir: destination directory (``<job>/in``)
    :returns: list of missing source files; always None.
    """

    final_filepath = outdir / Path(filepath).name
    shutil.copy2(str(filepath), str(final_filepath))

    missing_sources = None
    bpy.context.window_manager.raas_status = 'PARTIAL_DONE'
    return missing_sources


#############################################################################
# Operators: submit / abort / explore
#############################################################################

# Submits a new job:
#   1. validates the input file and the selected cluster preset,
#   2. prepares <job storage>/<timestamp>-<project>/in with the input data
#      and <job storage>/<...>/job/job.info with the job settings,
#   3. creates the remote job directory, uploads the input directory,
#   4. submits the job(s) to the scheduler and refreshes the job list.
class RAAS_OT_submit_job(
                        async_loop.AsyncModalOperatorMixin,
                        AuthenticatedRaasOperatorMixin,
                        Operator):
    """submit_job"""
    bl_idname = 'raas.submit_job'
    bl_label = 'Submit job'

    log = logging.getLogger('%s.RAAS_OT_submit_job' % __name__)

    async def async_execute(self, context):
        try:
            update_job_info_preset(context)

            if not await self.authenticate(context):
                self.quit()
                return

            # Refuse to start if the file hasn't been saved. It's okay if
            # it's dirty, but we do need a filename and a location.
            if context.scene.raas_blender_job_info_new.file_type == 'DEFAULT':
                if not os.path.exists(context.blend_data.filepath):
                    self.report({'ERROR'}, 'Please save your Blend file before using the braas-hpc addon.')
                    context.window_manager.raas_status = "ERROR"
                    context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

                    self.quit()
                    return
            else:
                if not os.path.exists(raas_connection.get_blendfile_fullpath(context)):
                    self.report({'ERROR'}, 'Blend file does not exist.')
                    context.window_manager.raas_status = "ERROR"
                    context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

                    self.quit()
                    return

            prefs = raas_pref.preferences()

            if prefs.cluster_presets[context.scene.raas_cluster_presets_index].is_enabled == False:
                self.report({'ERROR'}, 'Selected configuration is not active.')
                context.window_manager.raas_status = "ERROR"
                context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

                self.quit()
                return

            # Check the configuration was selected
            if context.scene.raas_blender_job_info_new.cluster_type == "" or \
                context.scene.raas_blender_job_info_new.job_partition == "" or \
                    context.scene.raas_blender_job_info_new.job_allocation == "":
                self.report({'ERROR'}, 'Select a configuration (cluster, partition, allocation).')
                context.window_manager.raas_status = "ERROR"
                context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

                self.quit()
                return

            # Check or create a project name (task)
            update_blendjob_project_name(context)

            if context.scene.raas_blender_job_info_new.job_project is None or \
                len(context.scene.raas_blender_job_info_new.job_project) == 0:
                job_project = Path(context.blend_data.filepath).stem
                context.scene.raas_blender_job_info_new.job_project = sanitize_project_name(job_project)
            else:
                # a manually entered name must be safe as well
                context.scene.raas_blender_job_info_new.job_project = sanitize_project_name(
                    context.scene.raas_blender_job_info_new.job_project)

            # Name directories: unique job name "<YYYY-MM-DD-HHMMSSff>-<project>"
            dt = datetime.now().isoformat('-').replace(':', '').replace('.', '')
            unique_dir = '%s-%s' % (dt[0:19], context.scene.raas_blender_job_info_new.job_project)
            outdir_in = Path(prefs.raas_job_storage_path) / unique_dir / 'in'
            outdir_in.mkdir(parents=True)

            missing_sources = None

            if context.scene.raas_blender_job_info_new.file_type == 'DEFAULT':
                # Save to a different file, specifically for Raas.
                context.window_manager.raas_status = 'SAVING'
                filepath = await submit_job_save_blendfile(context, outdir_in)
                context.scene.raas_blender_job_info_new.blendfile = filepath.name

            else: # OTHER or BLEND
                filepath = Path(raas_connection.get_blendfile_fullpath(context)).with_suffix('.blend')

            # Copy the input data into the job "in" directory.
            if context.scene.raas_blender_job_info_new.file_type == 'DEFAULT':
                missing_sources = await submit_job_bat_pack(filepath, context.scene.raas_blender_job_info_new.job_project, outdir_in)

                # remove the temporary packed copy
                self.log.info("Removing temporary file %s", filepath)
                filepath.unlink()
            elif context.scene.raas_blender_job_info_new.file_type == 'BLEND':
                shutil.copy2(str(filepath), str(outdir_in / filepath.name))
            else: # OTHER
                shutil.copytree(bpy.path.abspath(context.scene.raas_blender_job_info_new.blendfile_dir), str(outdir_in), dirs_exist_ok=True)

            # Save job info: serialize raas_blender_job_info_new to <job>/job/job.info
            job_info = context.scene.raas_blender_job_info_new
            job_info_dict = {
                'job_name': job_info.job_name,
                'job_email': job_info.job_email,
                'job_project': job_info.job_project,
                'job_walltime': job_info.job_walltime,
                'job_walltime_pre': job_info.job_walltime_pre,
                'job_walltime_post': job_info.job_walltime_post,
                'chunk_size': job_info.chunk_size,
                'max_jobs': raas_jobs.compute_jobs_from_chunk_size(job_info.frame_start, job_info.frame_end, job_info.chunk_size),
                'job_arrays': job_info.job_arrays,
                'job_type': job_info.job_type,
                'job_remote_dir': job_info.job_remote_dir,
                'job_allocation': job_info.job_allocation,
                'job_partition': job_info.job_partition,
                'frame_start': job_info.frame_start,
                'frame_end': job_info.frame_end,
                'frame_current': job_info.frame_current,
                'render_type': job_info.render_type,
                'cluster_type': job_info.cluster_type,
                'file_type': job_info.file_type,
                'blendfile_dir': job_info.blendfile_dir,
                'blendfile': job_info.blendfile
            }

            outdir_job = Path(prefs.raas_job_storage_path) / unique_dir / 'job'
            outdir_job.mkdir(parents=True, exist_ok=True)
            job_info_path = outdir_job / 'job.info'

            with open(job_info_path, 'w', encoding='utf-8', newline='\n') as f:
                json.dump(job_info_dict, f, indent=4)

            # Image/animation info
            update_blendjob_frame_range(context)
            context.scene.raas_blender_job_info_new.frame_current = context.scene.frame_current

            context.scene.raas_blender_job_info_new.job_name = unique_dir

            # Do a final report.
            if missing_sources:
                names = (ms.name for ms in missing_sources)
                self.report({'WARNING'}, 'Raas job created with missing files: %s' %
                            '; '.join(names))

            # Create the remote job directory structure.
            await context.scene.raas_config_functions.call_create_job(context, self.token)

            blender_job_info_new = context.scene.raas_blender_job_info_new

            local_storage_in = str(raas_connection.get_job_local_storage(blender_job_info_new.job_name))
            remote_storage_in = raas_connection.convert_path_to_linux(raas_connection.get_job_remote_storage(blender_job_info_new.job_name))

            submitted_job_info_ext_new = context.scene.raas_submitted_job_info_ext_new

            # Upload the local job directory to the cluster.
            fileTransfer = await raas_connection.start_transfer_files(context, submitted_job_info_ext_new.Id, self.token)
            await raas_connection.transfer_files_to_cluster(context, fileTransfer, local_storage_in, remote_storage_in, submitted_job_info_ext_new.Id, self.token)
            await raas_connection.end_transfer_files(context, fileTransfer, submitted_job_info_ext_new.Id, self.token)

            # Submit the job, then refresh the job list.
            await SubmitJob(context, self.token)

            await ListSchedulerJobsForCurrentUser(context, self.token)

            self.report({'INFO'}, 'Please refresh the list of tasks.')

        except Exception as e:
            traceback.print_exc()

            self.report({'ERROR'}, "Problem with submitting of job: %s: %s" % (e.__class__, e))
            context.window_manager.raas_status = "ERROR"
            context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

        self.quit()


class RAAS_OT_abort(Operator):
    """Aborts a running Raas file packing/transfer operation.
    """
    bl_idname = 'raas.abort'
    bl_label = 'Abort'

    @classmethod
    def poll(cls, context):
        return context.window_manager.raas_status != 'ABORTING'

    def execute(self, context):
        # NOTE: only sets the status; nothing currently checks for 'ABORTING'
        # (it was consumed by the former BAT packing code).
        context.window_manager.raas_status = 'ABORTING'
        return {'FINISHED'}


class RAAS_OT_explore_file_path(Operator):
    """Opens the Raas job storage path in a file explorer.

    If the path cannot be found, this operator tries to open its parent.
    """

    bl_idname = 'raas.explore_file_path'
    bl_label = 'Open in file explorer'

    path: StringProperty(name='Path', description='Path to explore', subtype='DIR_PATH') # type: ignore

    def execute(self, context):
        # Possibly open a parent of the path
        to_open = pathlib.Path(self.path)
        while to_open.parent != to_open:  # while we're not at the root
            if to_open.exists():
                break
            to_open = to_open.parent
        else:
            self.report({'ERROR'}, 'Unable to open %s or any of its parents.' % self.path)
            context.window_manager.raas_status = "ERROR"
            context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

            return {'CANCELLED'}
        to_open = str(to_open)

        if platform.system() == "Windows":
            os.startfile(to_open)

        elif platform.system() == "Darwin":
            subprocess.Popen(["open", to_open])

        else:
            subprocess.Popen(["xdg-open", to_open])

        return {'FINISHED'}


#############################################################################
# New job panel
#############################################################################

class RAAS_UL_ClusterPresets(bpy.types.UIList):
    '''Draws table items - allocation, cluster and partition name.'''
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        allocation_name = item.allocation_name if item.is_enabled else 'DISABLED'
        # .get(): an empty/unknown value must not break drawing of the whole list
        cluster_name = raas_config.Cluster_items_dict.get(item.cluster_name, item.cluster_name)
        job_type = raas_config.JobQueue_items_dict.get(item.job_type, item.job_type)

        if self.layout_type == 'GRID':
            layout.alignment = 'CENTER'
            layout.label(text=allocation_name)
            return

        if self.layout_type not in {'DEFAULT', 'COMPACT'}:
            return

        # Nested splits produce the same column widths as the header drawn in
        # RAAS_PT_NewJob (Allocation | Cluster | Partition | Type).
        row = layout.row(align=True)
        row.alignment = "LEFT"

        col1 = row.split(factor=0.25, align=True)
        col1.label(text=allocation_name)

        col2 = col1.split(factor=0.33, align=True)
        col2.label(text=cluster_name)

        col3 = col2.split(factor=0.50, align=True)
        col3.label(text=item.partition_name)
        col3.label(text=job_type)

    def filter_items(self, context, data, propname):
        """Custom filter: case-insensitive match on allocation, cluster or partition name."""

        ordered = []

        items = getattr(data, propname)
        filtered = [0] * len(items)

        for i, item in enumerate(items):
            if (self.filter_name.lower() in item.allocation_name.lower() or
                self.filter_name.lower() in item.cluster_name.lower() or
                self.filter_name.lower() in item.partition_name.lower()):
                filtered[i] |= self.bitflag_filter_item

        return filtered, ordered


def update_job_info_preset(context):
    '''
        This method updates RAAS_PG_BlenderJobInfo (cluster, queue, allocation, directory).
        This has to be called before accessing the cluster! I.e, before submission and monitoring -> the table of
        cluster presets controls what cluster to access.
    '''
    job_info = context.scene.raas_blender_job_info_new

    addon_prefs = raas_pref.preferences()
    if context.scene.raas_cluster_presets_index > -1 and len(addon_prefs.cluster_presets) > 0:
        preset = addon_prefs.cluster_presets[context.scene.raas_cluster_presets_index]
        job_info.job_remote_dir = preset.working_dir
        job_info.cluster_type = preset.cluster_name
        job_info.job_partition = preset.partition_name
        job_info.job_allocation = preset.allocation_name
        job_info.job_type = preset.job_type


# "New Job" sub-panel: cluster preset selection, job settings, input file, frame
# range, scheduling and the submit button. Disabled while an operation is running.
class RAAS_PT_NewJob(RaasButtonsPanel, Panel):
    bl_label = "New Job"
    bl_parent_id = "RAAS_PT_simplify"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        wm = context.window_manager

        blender_job_info_new = scene.raas_blender_job_info_new
        addonprefs = raas_pref.preferences()

        is_editable = wm.raas_status in {"IDLE", "ERROR", "DONE"}
        layout.enabled = is_editable

        layout.use_property_decorate = False

        LABEL_FACTOR = 0.22
        AUTO_FACTOR = 0.84

        # ------------------------------------------------------------
        # Helpers
        # ------------------------------------------------------------

        def section(parent, title, icon="NONE"):
            """Box with a header row; returns (box, body column)."""
            box = parent.box()
            header = box.row(align=True)
            header.label(text=title, icon=icon)
            body = box.column(align=True)
            return box, body

        def aligned_prop(parent, data, prop_name, label, factor=LABEL_FACTOR):
            """Label on the left, property (without its own label) on the right."""
            row = parent.row(align=True)
            split = row.split(factor=factor, align=True)

            left = split.row(align=True)
            left.alignment = "LEFT"
            left.label(text=label)

            right = split.row(align=True)
            right.prop(data, prop_name, text="")

            return right

        def aligned_label(parent, label, value, factor=LABEL_FACTOR, icon="NONE"):
            """Label on the left, read-only value on the right."""
            row = parent.row(align=True)
            split = row.split(factor=factor, align=True)

            left = split.row(align=True)
            left.label(text=label)

            right = split.row(align=True)
            right.label(text=str(value), icon=icon)

            return right

        # ------------------------------------------------------------
        # Allocation / cluster presets
        # ------------------------------------------------------------

        _, alloc_col = section(layout, "Allocation Preset", icon="NETWORK_DRIVE")

        # Column header, same split factors as RAAS_UL_ClusterPresets.draw_item().
        alloc_col_box = alloc_col.box()
        header = alloc_col_box.row(align=True)
        header.alignment = "LEFT"

        h1 = header.split(factor=0.25, align=True)
        h1.label(text="Allocation")

        h2 = h1.split(factor=0.33, align=True)
        h2.label(text="Cluster")

        h3 = h2.split(factor=0.50, align=True)
        h3.label(text="Partition")
        h3.label(text="Type")

        alloc_col.template_list(
            "RAAS_UL_ClusterPresets",
            "",
            addonprefs,
            "cluster_presets",
            scene,
            "raas_cluster_presets_index",
            rows=3,
        )

        # ------------------------------------------------------------
        # Job metadata
        # ------------------------------------------------------------

        _, job_col = section(layout, "Job Settings", icon="RENDER_ANIMATION")

        # Project Name + Auto on one row
        row = job_col.row(align=True)
        split = row.split(factor=LABEL_FACTOR, align=True)

        split.label(text="Project Name:")

        right = split.row(align=True)
        right_split = right.split(factor=AUTO_FACTOR, align=True)

        project_field = right_split.row(align=True)
        project_field.enabled = not blender_job_info_new.job_project_auto
        project_field.prop(blender_job_info_new, "job_project", text="")

        auto_row = right_split.row(align=True)
        auto_row.alignment = "RIGHT"
        auto_row.prop(blender_job_info_new, "job_project_auto", text="Auto")

        aligned_prop(job_col, blender_job_info_new, "job_email", "Email:")
        aligned_prop(job_col, blender_job_info_new, "render_type", "Render Type:")

        # ------------------------------------------------------------
        # Input file
        # ------------------------------------------------------------

        _, file_col = section(layout, "Input File", icon="FILE_FOLDER")

        aligned_prop(file_col, blender_job_info_new, "file_type", "File Type:")

        if blender_job_info_new.file_type == "OTHER":
            aligned_prop(file_col, blender_job_info_new, "blendfile_dir", "Directory:")
            aligned_prop(file_col, blender_job_info_new, "blendfile", "File:")
        elif blender_job_info_new.file_type == "BLEND":
            aligned_prop(file_col, blender_job_info_new, "blendfile_file", "File:")

        # ------------------------------------------------------------
        # Frame
        # ------------------------------------------------------------

        _, frame_col = section(layout, "Frame", icon="PREVIEW_RANGE")

        # DEFAULT renders the currently open scene, so its frame range can change at
        # any time. Properties can't be written during draw(), so display the scene's
        # live values directly rather than syncing them into blender_job_info_new here.
        show_scene_range = blender_job_info_new.frame_auto_detect and blender_job_info_new.file_type == 'DEFAULT'

        if blender_job_info_new.render_type == "IMAGE":
            aligned_prop(frame_col, scene, "frame_current", "Current Frame:")
        else:
            aligned_prop(frame_col, blender_job_info_new, "frame_auto_detect", "Frame Auto Detect:")

            frame_col_box_field = frame_col.column(align=True)
            frame_col_box_field.enabled = not blender_job_info_new.frame_auto_detect
            if show_scene_range:
                aligned_prop(frame_col_box_field, scene, "frame_start", "Frame Start:")
                aligned_prop(frame_col_box_field, scene, "frame_end", "Frame End:")
            else:
                aligned_prop(frame_col_box_field, blender_job_info_new, "frame_start", "Frame Start:")
                aligned_prop(frame_col_box_field, blender_job_info_new, "frame_end", "Frame End:")

        # ------------------------------------------------------------
        # Render scheduling
        # ------------------------------------------------------------

        _, render_col = section(layout, "Render Scheduling", icon="TIME")

        aligned_prop(render_col, blender_job_info_new, "job_walltime", "Walltime [min]:")

        if blender_job_info_new.render_type != "IMAGE":
            aligned_prop(render_col, blender_job_info_new, "chunk_size", "Chunk Size:")

            jobs_count = raas_jobs.compute_jobs_from_chunk_size(
                scene.frame_start if show_scene_range else blender_job_info_new.frame_start,
                scene.frame_end if show_scene_range else blender_job_info_new.frame_end,
                blender_job_info_new.chunk_size,
            )

            aligned_label(
                render_col,
                "Jobs/Nodes:",
                jobs_count,
                icon="MOD_PARTICLES",
            )

            aligned_prop(render_col, blender_job_info_new, "job_arrays", "Job Arrays:")

        # ------------------------------------------------------------
        # Submit
        # ------------------------------------------------------------

        submit_box = layout.box()
        submit_col = submit_box.column(align=True)

        if not is_editable:
            submit_col.label(
                text="Job submission is disabled while RAAS is busy.",
                icon="INFO",
            )

        submit_row = submit_col.row(align=True)
        submit_row.scale_y = 1.25
        submit_row.operator(
            RAAS_OT_submit_job.bl_idname,
            text="Submit Job",
            icon="RENDER_ANIMATION",
        )


#############################################################################
# Legacy HEAppE REST calls (kept for the registered operators)
#############################################################################

async def GetCurrentInfoForJob(context, job_id: int, token: str) -> None:
    """Returns the current info of a job from the HEAppE JobManagement REST API."""

    data = {
        "SubmittedJobInfoId": job_id,
        "SessionCode": token
    }

    info_job = await raas_server.post("JobManagement/GetCurrentInfoForJob", data)

    return info_job


class RAAS_OT_GetCurrentInfoForJob(
                        async_loop.AsyncModalOperatorMixin,
                        AuthenticatedRaasOperatorMixin,
                        Operator):
    """GetCurrentInfoForJob"""
    bl_idname = 'raas.get_current_info_for_job'
    bl_label = 'Get Current Info For Job'

    async def async_execute(self, context):

        if not await self.authenticate(context):
            self.quit()
            return

        try:
            await GetCurrentInfoForJob(context, self.token)
        except Exception as e:
            traceback.print_exc()

            self.report({'ERROR'}, "Problem with getting curent jobinfo: %s: %s" % (e.__class__, e))
            context.window_manager.raas_status = "ERROR"
            context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

        self.quit()


async def GetUserGroupResourceUsageReport(context, token):
    """Requests the resource usage report of the user group (HEAppE JobReporting API).

    The response is currently not used.
    """
    data = {
        "GroupId": 1,
        "StartTime": "2000-01-01T12:00:00.000Z",
        "EndTime": "2100-01-01T12:00:00.000Z",
        "SessionCode": token
    }

    await raas_server.post("JobReporting/GetUserGroupResourceUsageReport", data)


class RAAS_OT_GetUserGroupResourceUsageReport(
                        async_loop.AsyncModalOperatorMixin,
                        AuthenticatedRaasOperatorMixin,
                        Operator):
    """returns a resource usage for user group"""
    bl_idname = 'raas.get_user_group_resource_usage_report'
    bl_label = 'Get User Group Resource Usage Report'

    async def async_execute(self, context):

        if not await self.authenticate(context):
            self.quit()
            return

        try:
            await GetUserGroupResourceUsageReport(context, self.token)
        except Exception as e:
            traceback.print_exc()

            self.report({'ERROR'}, "Problem with getting report: %s: %s" % (e.__class__, e))
            context.window_manager.raas_status = "ERROR"
            context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

        self.quit()


#############################################################################
# Listing jobs
#############################################################################
#
# Every submitted job has a "<job name>.job" status file in the remote project
# directory. The listing reads all of them with a single
# `grep --with-filename "" *.job` and parses the output in raas_jobs.

# Shell snippet (run in the job storage directory) that re-reads sacct for every
# <job_name>.job file whose job is still shown as unfinished, see ListSlurmJobsForCurrentUser.
SLURM_REFRESH_JOB_FILES_CMD = (
    'for f in *.job; do '
    '[ -f "$f" ] || continue; '
    'awk \'NR>2 && $3 ~ /^(PENDING|RUNNING|REQUEUED|CONFIGURING|COMPLETING|SUSPENDED|RESIZING)/ {u=1} END {exit !u}\' "$f" || continue; '
    'ids=$(awk \'NR>2 {sub(/[._].*/, "", $1); print $1}\' "$f" | sort -u | paste -sd, -); '
    '[ -n "$ids" ] || continue; '
    'sacct -j "$ids" --format=JobID%20,Jobname%50,state,Submit,start,end 2>/dev/null | grep -v "\\." > "$f.tmp"; '
    'if [ "$(wc -l < "$f.tmp")" -gt 2 ]; then mv "$f.tmp" "$f"; else rm -f "$f.tmp"; fi; '
    'done; '
)


async def ListSlurmJobsForCurrentUser(context, token):
    """Lists remote Slurm jobs by parsing job files.

    Args:
        context: Blender context
        token: Authentication token
    """

    prefs = raas_pref.preferences()
    preset = prefs.cluster_presets[bpy.context.scene.raas_cluster_presets_index]

    # Setup and execute remote command
    server = context.scene.raas_config_functions.call_get_da_server(context)
    cmd = raas_connection.CmdCreateProjectGroupFolder(context)
    await raas_connection.ssh_command(server, cmd, preset)
    remote_path = raas_connection.get_direct_access_remote_storage(context)

    # The <job_name>.job files are written at submission, by the running job and by
    # job_finish.sh, which only runs after a successful render (afterok). A job cancelled
    # in the queue or killed while running would keep PENDING/RUNNING forever, so the
    # files still showing an unfinished state are refreshed from sacct first.
    cmd = 'cd ' + raas_connection.shell_quote_path(remote_path) + ' && ' + SLURM_REFRESH_JOB_FILES_CMD + \
        'grep --with-filename "" *.job'

    try:
        res = await raas_connection.ssh_command(server, cmd, preset)
    except Exception:
        # grep fails when there are no *.job files, i.e. no jobs were submitted yet.
        print("No tasks to refresh in the selected project.")
        context.scene.raas_list_jobs.clear()
        context.scene.raas_list_jobs_index = -1
        return

    if not res.strip():
        context.scene.raas_list_jobs.clear()
        context.scene.raas_list_jobs_index = -1
        return

    # Parse job data
    jobs_data = raas_jobs.slurm_parse_slurm_job_lines(res, context.scene.raas_blender_job_info_new.cluster_type, context.scene.raas_blender_job_info_new.job_type)

    # Update UI
    raas_jobs.update_job_list(context, jobs_data)


async def ListPBSJobsForCurrentUser(context, token):
    """Lists remote PBS jobs by parsing job files.

    Args:
        context: Blender context
        token: Authentication token
    """

    prefs = raas_pref.preferences()
    preset = prefs.cluster_presets[bpy.context.scene.raas_cluster_presets_index]

    # Setup and execute remote command
    server = context.scene.raas_config_functions.call_get_da_server(context)
    cmd = raas_connection.CmdCreateProjectGroupFolder(context)
    await raas_connection.ssh_command(server, cmd, preset)
    remote_path = raas_connection.get_direct_access_remote_storage(context)

    cmd = 'cd ' + raas_connection.shell_quote_path(remote_path) + ' && grep --with-filename "" *.job'

    try:
        res = await raas_connection.ssh_command(server, cmd, preset)
    except Exception:
        # grep fails when there are no *.job files, i.e. no jobs were submitted yet.
        print("No tasks to refresh in the selected project.")
        context.scene.raas_list_jobs.clear()
        context.scene.raas_list_jobs_index = -1
        return

    if not res.strip():
        context.scene.raas_list_jobs.clear()
        context.scene.raas_list_jobs_index = -1
        return

    # Parse job data
    jobs_data = raas_jobs.pbs_parse_pbs_job_lines(res, context.scene.raas_blender_job_info_new.cluster_type, context.scene.raas_blender_job_info_new.job_type)

    # Update UI
    raas_jobs.update_job_list(context, jobs_data)


async def ListSchedulerJobsForCurrentUser(context, token):
    """Lists remote jobs by parsing job files based on the scheduler type.

    Args:
        context: Blender context
        token: Authentication token
    """
    scheduler = context.scene.raas_config_functions.call_get_scheduler_from_context(context)

    if scheduler == 'SLURM':
        await ListSlurmJobsForCurrentUser(context, token)
    elif scheduler == 'PBS':
        await ListPBSJobsForCurrentUser(context, token)
    else:
        raise ValueError(f"Unsupported scheduler type: {scheduler}")


class RAAS_OT_ListJobsForCurrentUser(
                        async_loop.AsyncModalOperatorMixin,
                        AuthenticatedRaasOperatorMixin,
                        Operator):
    """returns a list of basic information describing all user jobs"""
    bl_idname = 'raas.list_jobs_for_current_user'
    bl_label = 'Refresh jobs'

    async def async_execute(self, context):
        update_job_info_preset(context)

        if not await self.authenticate(context):
            self.quit()
            return

        try:
            await ListSchedulerJobsForCurrentUser(context, self.token)
        except Exception as e:
            traceback.print_exc()

            self.report({'ERROR'}, "Problem with refresh: %s: %s" % (e.__class__, e))
            context.window_manager.raas_status = "ERROR"
            context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

        self.quit()


#############################################################################
# Submitting, cancelling and deleting jobs
#############################################################################

async def SubmitJob(context, token):
    """Submits the prepared job(s) to the scheduler over SSH.

    Runs the submit command built by raas_jobs.CmdCreateJob() (one line of output,
    i.e. one scheduler job id, is expected per task) and then writes the initial
    "<job name>.job" status file used by the job listing.
    """
    prefs = raas_pref.preferences()
    preset = prefs.cluster_presets[bpy.context.scene.raas_cluster_presets_index]

    server = context.scene.raas_config_functions.call_get_da_server(context)
    cmd, len_tasks = raas_jobs.CmdCreateJob(context)
    if len(cmd) > 0:  # number of characters
        res = await raas_connection.ssh_command(server, cmd, preset)
        if len(res.split('\n')) - 1 < len_tasks: # number of returned jobs
            raise Exception("ssh command (CmdCreateJob) failed: %s" % cmd)

        cmd = raas_jobs.CmdCreateStatJobFile(context, res)
        if len(cmd) > 0:
            # Give the scheduler a moment to register the new jobs.
            await asyncio.sleep(3)
            res = await raas_connection.ssh_command(server, cmd, preset)


async def CancelPBSJob(context, token):
    """Cancels the selected PBS job.

    Reads the PBS job ids ("Id: <id>" lines) from the job's .job file, deletes
    them with ``qdel``, marks the job file state as cancelled (``X``) and appends
    the finish time.
    """
    idx = context.scene.raas_list_jobs_index
    item = context.scene.raas_list_jobs[idx]

    prefs = raas_pref.preferences()
    preset = prefs.cluster_presets[bpy.context.scene.raas_cluster_presets_index]

    server = context.scene.raas_config_functions.call_get_da_server(context)
    remote_path = raas_connection.get_direct_access_remote_storage(context)
    job_file = raas_connection.shell_quote_path('%s/%s.job' % (remote_path, item.Name))
    cmd = 'grep Id ' + job_file
    res = await raas_connection.ssh_command(server, cmd, preset)
    if len(res) < 3:
        raise Exception("ssh command failed: %s" % cmd)

    jobs = res.split('\n')
    for job in jobs:
        parts = job.split(': ', 1)
        if len(parts) == 2 and parts[1].strip():
            cmd = 'qdel -W force ' + raas_connection.shell_quote(parts[1].strip())
            res = await raas_connection.ssh_command(server, cmd, preset)

    cmd = ("sed -i -e 's/job_state = R/job_state = X/g' -e 's/job_state = Q/job_state = X/g' %s;"
           "echo '   ' ftime = $(date) >> %s" % (job_file, job_file))
    res = await raas_connection.ssh_command(server, cmd, preset)


async def CancelSlurmJob(context, token):
    """Cancels the selected Slurm job.

    The job's .job file contains `sacct`-like output, e.g.::

        JobID           JobName      State              Submit               Start                 End
        ------------ ---------- ---------- ------------------- ------------------- -------------------
        2601              test2    RUNNING 2023-05-23T14:12:47 2023-05-23T14:12:47             Unknown

    Lines in an active state are rewritten in place (state CANCELLED, end time now),
    keeping the column widths taken from the "----" separator line, and the job is
    cancelled with ``scancel``.
    """
    idx = context.scene.raas_list_jobs_index
    item = context.scene.raas_list_jobs[idx]

    prefs = raas_pref.preferences()
    preset = prefs.cluster_presets[bpy.context.scene.raas_cluster_presets_index]

    server = context.scene.raas_config_functions.call_get_da_server(context)
    remote_path = raas_connection.get_direct_access_remote_storage(context)
    job_file = raas_connection.shell_quote_path('%s/%s.job' % (remote_path, item.Name))
    cmd = 'grep "" ' + job_file
    res = await raas_connection.ssh_command(server, cmd, preset)

    active_states = ['RUNNING', 'COMPLETING', 'SUSPENDED', 'RESIZING', 'STAGE_OUT',
                     'PENDING', 'CONFIGURING', 'REQUEUE_HOLD', 'REQUEUED', 'REQUEUE_FED']

    slurmId = None
    spaces = []  # column widths, taken from the "----" separator line
    new_lines = []
    changed = False
    for line in res.split('\n'):
        elements = line.split()
        if len(elements) >= 3:
            if "----" in elements[0]:
                spaces = [len(e) for e in elements]
            elif elements[0] != "JobID":
                # Job ID of the job (array elements look like 1234_5, steps like 1234.batch)
                job_id = elements[0].split('.')[0].split('_')[0]
                if slurmId is None and job_id.isdigit():
                    slurmId = job_id

                if elements[2] in active_states and spaces:
                    elements[2] = 'CANCELLED'
                    elements[-1] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
                    line = ''.join(f"{el:>{sp}} " for el, sp in zip(elements, spaces))
                    changed = True
        new_lines.append(line)

    if slurmId is None:
        raise Exception("No Slurm job ID found in %s.job" % item.Name)

    # Store the updated states (the file is rewritten as a whole)
    if changed:
        cmd = 'printf "%s" ' + raas_connection.shell_quote('\n'.join(new_lines)) + ' > ' + job_file
        res = await raas_connection.ssh_command(server, cmd, preset)

    cmd = 'scancel -f ' + raas_connection.shell_quote(slurmId)
    res = await raas_connection.ssh_command(server, cmd, preset)


async def CancelJob(context, token):
    """Cancels the selected job using the scheduler of the selected cluster."""
    scheduler = context.scene.raas_config_functions.call_get_scheduler_from_context(context)

    if scheduler == 'SLURM':
        return await CancelSlurmJob(context, token)
    elif scheduler == 'PBS':
        return await CancelPBSJob(context, token)
    else:
        raise ValueError("Unknown scheduler type: {}".format(scheduler))


class RAAS_OT_CancelJob(
                        async_loop.AsyncModalOperatorMixin,
                        AuthenticatedRaasOperatorMixin,
                        Operator):

    """cancels a running job"""
    bl_idname = 'raas.cancel_job'
    bl_label = 'Cancel Job'

    async def async_execute(self, context):

        if not await self.authenticate(context):
            self.quit()
            return

        try:
            await CancelJob(context, self.token)
            await ListSchedulerJobsForCurrentUser(context, self.token)
        except Exception as e:
            traceback.print_exc()

            self.report({'ERROR'}, "Problem with canceling of job: %s: %s" % (e.__class__, e))
            context.window_manager.raas_status = "ERROR"
            context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

        self.quit()


async def DeleteJob(context, token):
    """Placeholder: deleting jobs is not implemented.

    Only validates the selection (raises IndexError when no job is selected).
    """
    idx = context.scene.raas_list_jobs_index
    context.scene.raas_list_jobs[idx]


class RAAS_OT_DeleteJob(
                        async_loop.AsyncModalOperatorMixin,
                        AuthenticatedRaasOperatorMixin,
                        Operator):

    """delete a running job"""
    bl_idname = 'raas.delete_job'
    bl_label = 'Delete Job'

    async def async_execute(self, context):

        if not await self.authenticate(context):
            self.quit()
            return

        try:
            await DeleteJob(context, self.token)
            await ListSchedulerJobsForCurrentUser(context, self.token)
        except Exception as e:
            traceback.print_exc()

            self.report({'ERROR'}, "Problem with deleting of job: %s: %s" % (e.__class__, e))
            context.window_manager.raas_status = "ERROR"
            context.window_manager.raas_status_txt = "There is an error! Check Info Editor!"

        self.quit()


# "Jobs" sub-panel: table of jobs on the cluster, refresh/cancel buttons, details of
# the selected job, its local storage path and a button to download its results.
class RAAS_PT_ListJobs(RaasButtonsPanel, Panel):
    bl_label = "Jobs"
    bl_parent_id = "RAAS_PT_simplify"

    def draw(self, context):
        layout = self.layout

        layout.enabled = context.window_manager.raas_status in {'IDLE', 'ERROR', 'DONE'}

        # header
        box = layout.box()

        row = box.row()

        col = row.column()
        col.label(text="Id")
        col = row.column()
        col.label(text="Project")
        col = row.column()
        col.label(text="Cluster")
        col = row.column()
        col.label(text="State")

        # table
        row = layout.row()
        row.template_list("RAAS_UL_SubmittedJobInfoExt", "", context.scene, "raas_list_jobs", context.scene, "raas_list_jobs_index")

        # buttons
        row = layout.row()
        row.operator(RAAS_OT_ListJobsForCurrentUser.bl_idname, text='Refresh')
        row.operator(RAAS_OT_CancelJob.bl_idname, text='Cancel')

        idx = context.scene.raas_list_jobs_index

        if idx != -1 and len(context.scene.raas_list_jobs) > 0:

            # Read-only details of the selected job.
            item = context.scene.raas_list_jobs[idx]
            box = layout.box()
            box.enabled = False

            box.label(text=('Job: %d' % item.Id))
            box.prop(item, "Name")
            box.prop(item, "Project")
            box.prop(item, "SubmitTime")
            box.prop(item, "StartTime")
            box.prop(item, "EndTime")
            box.prop(item, "State")

            box = layout.box()

            local_storage = str(raas_connection.get_job_local_storage(item.Name))
            paths_layout = box.column(align=True)
            labeled_row = paths_layout.split(**raas_pref.factor(0.25), align=True)
            labeled_row.label(text='Storage Path:')
            prop_btn_row = labeled_row.row(align=True)
            prop_btn_row.label(text=local_storage)
            props = prop_btn_row.operator(RAAS_OT_explore_file_path.bl_idname,
                                          text='', icon='DISK_DRIVE')
            props.path = local_storage

            row = box.row()
            row.operator(RAAS_OT_download_files.bl_idname, text='Download results')


#############################################################################
# Cleanup and registration
#############################################################################

@bpy.app.handlers.persistent
def cleanup_on_exit(dummy=None, *args):
    """Cleanup SSH connections and tunnels.

    Registered as a load_pre handler (a new file is being loaded) and also called
    directly from unregister() when the add-on is disabled.
    """
    try:
        if hasattr(bpy.context.scene, 'raas_session'):
            session = bpy.context.scene.raas_session
            if session:
                print("[cleanup_on_exit] Closing SSH connections...")
                session.paramiko_close()
                print("[cleanup_on_exit] SSH connections closed successfully")

    except Exception as e:
        print(f"[cleanup_on_exit] Error during cleanup: {e}")


# All RAAS* classes defined above, in definition order. The order matters:
# property groups must be registered before the classes that use them and parent
# panels before their sub-panels.
_rna_classes = []
_rna_classes.extend(
    cls for cls in locals().values()
    if (isinstance(cls, type)
        and cls.__name__.startswith('RAAS')
        and cls not in _rna_classes)
)


def register():
    bpy.app.handlers.load_pre.append(cleanup_on_exit)

    for cls in _rna_classes:
        bpy.utils.register_class(cls)

    scene = bpy.types.Scene
    # SKIP_SAVE: the job state is runtime only and is not stored in .blend files.
    scene.raas_cluster_presets_index = bpy.props.IntProperty(default=-1, options={'SKIP_SAVE'})
    scene.raas_list_jobs = bpy.props.CollectionProperty(type=RAAS_PG_SubmittedJobInfoExt, options={'SKIP_SAVE'})
    scene.raas_list_jobs_index = bpy.props.IntProperty(default=-1, options={'SKIP_SAVE'})
    scene.raas_blender_job_info_new = bpy.props.PointerProperty(type=RAAS_PG_BlenderJobInfo, options={'SKIP_SAVE'})
    scene.raas_submitted_job_info_ext_new = bpy.props.PointerProperty(type=RAAS_PG_SubmittedJobInfoExt, options={'SKIP_SAVE'})
    scene.raas_total_core_hours_usage = bpy.props.IntProperty(default=0)

    # Plain Python objects stored as class attributes of bpy.types.Scene (not RNA
    # properties), shared by all scenes: the SSH session and the cluster config helpers.
    scene.raas_session = raas_connection.RaasSession()
    if not hasattr(scene, 'raas_config_functions'):
        scene.raas_config_functions = raas_config.RaasConfigFunctions()

    # Add-on status shown in the main panel (see RAAS_PT_simplify).
    bpy.types.WindowManager.raas_status = EnumProperty(
        items=[
            ('IDLE', 'IDLE', 'Not doing anything.'),
            ('SAVING', 'SAVING', 'Saving your file.'),
            ('INVESTIGATING', 'INVESTIGATING', 'Finding all dependencies.'),
            ('TRANSFERRING', 'TRANSFERRING', 'Transferring all dependencies.'),
            ('COMMUNICATING', 'COMMUNICATING', 'Communicating with Raas Server.'),
            ('DONE', 'DONE', 'Not doing anything, but doing something earlier.'),
            ('ERROR', 'ERROR', 'Something is wrong.'),
            ('PARTIAL_DONE', 'PARTIAL_DONE', 'Partial done.'),
            ('ABORTING', 'ABORTING', 'User requested we stop doing something.'),
        ],
        name='raas_status',
        default='IDLE',
        description='Current status of the Raas add-on',
        update=redraw
        )

    bpy.types.WindowManager.raas_status_txt = StringProperty(
        name='Raas Status',
        default='',
        description='Textual description of what Raas is doing',
        update=redraw)

    bpy.types.WindowManager.raas_progress = IntProperty(
        name='Raas Progress',
        default=0,
        description='File transfer progress',
        subtype='PERCENTAGE',
        min=0,
        max=100,
        update=redraw)


def unregister():

    if cleanup_on_exit in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(cleanup_on_exit)

    # Also cleanup immediately on addon disable
    cleanup_on_exit()

    for cls in _rna_classes:
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            log.warning('Unable to unregister class %r, probably already unregistered', cls)

    # Remove the properties added in register(). raas_config_functions is kept on
    # purpose: it may be replaced by another add-on (see register()).
    for owner, names in ((bpy.types.WindowManager, ('raas_status', 'raas_status_txt', 'raas_progress')),
                         (bpy.types.Scene, ('raas_cluster_presets_index', 'raas_list_jobs', 'raas_list_jobs_index',
                                            'raas_blender_job_info_new', 'raas_submitted_job_info_ext_new',
                                            'raas_total_core_hours_usage', 'raas_session'))):
        for name in names:
            try:
                delattr(owner, name)
            except AttributeError:
                pass
