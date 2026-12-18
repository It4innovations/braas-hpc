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

"""Add-on preferences of BRaaS-HPC.

Contains the AddonPreferences class with the cluster presets (one preset per
cluster/project/account), operators for installing the Python dependencies,
installing the helper scripts and Blender on the clusters, finding the remote
working directories, testing SSH connections and generating/uploading SSH keys.
"""

import importlib
import sys
import subprocess
from collections import namedtuple
import functools
import logging
import os.path
import re
import tempfile
import uuid

import bpy
from bpy.types import AddonPreferences, Operator
from bpy.props import StringProperty, EnumProperty, BoolProperty, IntProperty

from . import async_loop
from . import raas_server
from . import raas_config
from . import raas_connection

ADDON_NAME = 'braas_hpc'

log = logging.getLogger(__name__)


##################################################
# Secrets (passwords and key passphrases)
#
# Secrets are kept in memory for the running Blender session only and are
# never written to userpref.blend: the secret properties use get/set callbacks
# backed by _SESSION_SECRETS instead of stored values. A cluster preset is
# identified by its hidden, persistent ``secret_id``.
##################################################

_SESSION_SECRETS = {}

SECRET_NOTE = 'Passwords and passphrases are kept only until Blender is closed (never saved)'


def _secret_owner(owner, create):
    """Return the key of the secret owner (a cluster preset or the preferences)."""
    if not hasattr(owner, 'secret_id'):
        return 'preferences'
    if not owner.secret_id and create:
        owner.secret_id = uuid.uuid4().hex
    return owner.secret_id or None


def SecretProperty(name, label, description=''):
    """A password StringProperty whose value lives only in memory (see above)."""

    def get_secret(self):
        owner = _secret_owner(self, create=False)
        return _SESSION_SECRETS.get((owner, name), '') if owner else ''

    def set_secret(self, value):
        owner = _secret_owner(self, create=True)
        if value:
            _SESSION_SECRETS[(owner, name)] = value
        else:
            _SESSION_SECRETS.pop((owner, name), None)

    return StringProperty(
        name=label,
        description=(description + '. ' if description else '') + 'Kept in memory only, never saved',
        subtype='PASSWORD',
        get=get_secret,
        set=set_secret,
    )


# (owner kind, property name) of all secret properties
_PRESET_SECRETS = ('raas_da_password', 'raas_private_key_password')
_PREFERENCES_SECRETS = ('raas_password', 'raas_gen_password')


def _take_legacy_preferences_secrets():
    """Read and clear the secrets saved in the add-on preferences by older versions.

    The stored values of the get/set properties are not accessible through
    RaasPreferences, so a temporary AddonPreferences class with ordinary
    properties of the same names is registered first. Must be called before
    RaasPreferences is registered. Returns {name: value} of the found secrets.
    """
    class LegacyPreferences(AddonPreferences):
        bl_idname = ADDON_NAME
        raas_password: StringProperty() # type: ignore
        raas_gen_password: StringProperty() # type: ignore

    found = {}
    addon = bpy.context.preferences.addons.get(ADDON_NAME)
    if addon is None:
        return found

    bpy.utils.register_class(LegacyPreferences)
    try:
        prefs = addon.preferences
        for name in _PREFERENCES_SECRETS:
            value = getattr(prefs, name, '')
            if value:
                found[name] = value
                setattr(prefs, name, '')  # the saved value is cleared
    finally:
        bpy.utils.unregister_class(LegacyPreferences)
    return found


def _remove_stored_secrets(legacy_preferences_secrets=None):
    """Move secrets saved by older add-on versions from userpref.blend into memory.

    Older versions stored the secret properties as ordinary IDProperties.
    Those of the cluster presets are deleted here, those of the preferences
    were already cleared by _take_legacy_preferences_secrets(). The
    preferences are then marked as modified, so the next save of the
    preferences no longer contains them.
    """
    prefs = preferences()
    removed = False

    for name, value in (legacy_preferences_secrets or {}).items():
        setattr(prefs, name, value)
        removed = True

    for preset in prefs.cluster_presets:
        for name in _PRESET_SECRETS:
            if name in preset.keys():
                value = preset.get(name)
                del preset[name]
                if isinstance(value, str) and value:
                    setattr(preset, name, value)
                removed = True

    if removed:
        bpy.context.preferences.is_dirty = True
        log.info('Removed saved passwords from the preferences (they are kept in memory only)')


@functools.lru_cache()
def factor(factor: float) -> dict:
    """Construct the keyword argument for UILayout.split(), i.e. {'factor': factor}."""
    return {'factor': factor}

##################################################


def show_message_box(message="", title="BRaaS-HPC", icon='INFO'):
    """Show a popup with a single-line message.

    Without a window (background mode, e.g. scripted use) a popup would crash
    Blender, so the message is printed instead.
    """

    wm = bpy.context.window_manager
    if bpy.app.background or wm is None or len(wm.windows) == 0:
        print("%s: %s: %s" % (title, icon, message))
        return

    def draw(self, context):
        self.layout.label(text=message)

    wm.popup_menu(draw, title=title, icon=icon)


##################################################

# Python packages installed into Blender's Python by "Install dependencies".
# module: import name, package: pip package name, name: global name (None = module).
Dependency = namedtuple("Dependency", ["module", "package", "name"])
python_dependencies = (Dependency(module="paramiko", package="paramiko", name=None),
                       Dependency(module="scp", package="scp", name=None),
                       Dependency(module="asyncssh", package="asyncssh", name=None),
                       Dependency(module="blender_asset_tracer", package="blender_asset_tracer", name=None),
                       )


def import_module(module_name, global_name=None, reload=True):
    """Import (or reload) a module and store it in this module's globals."""
    if global_name is None:
        global_name = module_name

    if global_name in globals():
        importlib.reload(globals()[global_name])
    else:
        # Attempt to import the module and assign it to globals dictionary. This allow to access the module under
        # the given name, just like the regular import would.
        globals()[global_name] = importlib.import_module(module_name)


def install_pip():
    """Make sure pip is available in Blender's Python and upgrade it."""
    try:
        python_exe = sys.executable

        # Check if pip is already installed
        subprocess.run([python_exe, "-m", "pip", "--version"], check=True)

        # Upgrade
        subprocess.run([python_exe, "-m", "pip", "install",
                       "--upgrade", "pip"], check=True)

    except subprocess.CalledProcessError:
        import ensurepip

        ensurepip.bootstrap()
        os.environ.pop("PIP_REQ_TRACKER", None)


def install_and_import_module(module_name, package_name=None, global_name=None):
    """Install a package with pip (outside the user site-packages) and import it."""
    if package_name is None:
        package_name = module_name

    if global_name is None:
        global_name = module_name

    # Create a copy of the environment variables and modify them for the subprocess call
    environ_copy = dict(os.environ)
    environ_copy["PYTHONNOUSERSITE"] = "1"

    python_exe = sys.executable

    subprocess.run([python_exe, "-m", "pip", "install",
                   package_name], check=True, env=environ_copy)

    # The installation succeeded, attempt to import the module again
    import_module(module_name, global_name)

################################################################


def _paramiko_generate_ssh_key(private_filepath, public_filepath, password):
    """Generate an RSA key pair; the private key is encrypted with password."""
    import paramiko
    key = paramiko.RSAKey.generate(2048)
    key.write_private_key_file(private_filepath, password)

    public_key = "%s %s" % (key.get_name(), key.get_base64())
    with open(public_filepath, "w") as f:
        f.write(public_key)


class RAAS_OT_generate_sshkey(Operator):
    bl_idname = 'raas.generate_sshkey'
    bl_label = 'Generate a public/private key pair'
    bl_description = ("Generate SSH Key")

    def execute(self, context):
        try:
            if not preferences().check_valid_settings_gen(type='GENERATE'):
                return {"CANCELLED"}

            if len(preferences().raas_gen_public_key_path) == 0:
                preferences().raas_gen_public_key_path = preferences(
                ).raas_job_storage_path + '/raas_gen.public.key'

            if len(preferences().raas_gen_private_key_path) == 0:
                preferences().raas_gen_private_key_path = preferences(
                ).raas_job_storage_path + '/raas_gen.private.key'

            _paramiko_generate_ssh_key(preferences().raas_gen_private_key_path, preferences(
            ).raas_gen_public_key_path, preferences().raas_gen_password)

        except Exception as e:
            import traceback
            traceback.print_exc()

            self.report({'ERROR'}, "Problem with %s: %s: %s" %
                        (self.bl_label, e.__class__, e))
            return {"CANCELLED"}

        self.report({'INFO'}, "'%s' finished" % (self.bl_label))
        return {"FINISHED"}


class RAAS_OT_upload_sshkey(Operator):
    bl_idname = 'raas.upload_sshkey'
    bl_label = 'Upload public key'
    bl_description = ("Upload SSH Key")

    def execute(self, context):
        try:
            if not preferences().check_valid_settings_gen():
                return {"CANCELLED"}

            if len(preferences().raas_gen_public_key_path) > 0:
                with open(preferences().raas_gen_public_key_path) as f:
                    public_key = f.readlines()

                bpy.context.window_manager.clipboard = public_key[0]

            import webbrowser
            if preferences().raas_account_type == "EDUID":
                webbrowser.open(
                    'https://signup.e-infra.cz/fed/registrar/?vo=IT4Innovations', new=2)
            else:
                webbrowser.open('https://extranet.it4i.cz/ssp/?action=changesshkey&login=%s' %
                                preferences().raas_gen_username, new=2)

        except Exception as e:
            import traceback
            traceback.print_exc()

            self.report({'ERROR'}, "Problem with %s: %s: %s" %
                        (self.bl_label, e.__class__, e))
            return {"CANCELLED"}

        self.report({'INFO'}, "'%s' finished" % (self.bl_label))
        return {"FINISHED"}


class RAAS_OT_install_scripts(Operator):
    """Clone the scripts repository and install Blender on all enabled clusters.

    Every cluster with at least one enabled preset is installed once, using
    its first enabled preset for the SSH connection. The "installed" flags
    are set only when all clusters succeeded. With ``update`` (the Update
    button) the scripts and Blender are reinstalled even if already installed.
    """
    bl_idname = 'raas.install_scripts'
    bl_label = 'Install scripts on the cluster'
    bl_description = ("Install (or update) the scripts and Blender on all enabled clusters")

    update: BoolProperty(
        name='Update',
        description='Reinstall the scripts and Blender even if they are already installed',
        default=False,
        options={'SKIP_SAVE'}
    ) # type: ignore

    preset_index: IntProperty(
        name='Preset',
        description='Install only with this cluster preset (-1: all enabled presets)',
        default=-1,
        options={'SKIP_SAVE'}
    ) # type: ignore

    with_blender: BoolProperty(
        name='Blender',
        description='Install Blender too (with one preset only)',
        default=True,
        options={'SKIP_SAVE'}
    ) # type: ignore

    def execute(self, context):
        prefs = preferences()
        functions = context.scene.raas_config_functions
        single = 0 <= self.preset_index < len(prefs.cluster_presets)

        # Every enabled preset with its own cluster, user or install paths (presets that differ
        # only in project, partition etc. share one installation)
        presets = {}
        for i, p in enumerate(prefs.cluster_presets):
            if single and i != self.preset_index:
                continue
            if not p.is_enabled and not single:
                continue
            key = (p.cluster_name, p.raas_da_username, scripts_path_for_preset(p, prefs),
                   blender_path_for_preset(p, prefs), blender_link_for_preset(p, prefs))
            presets.setdefault(key, p)

        if not presets:
            self.report({'ERROR'}, "No enabled cluster preset")
            return {"CANCELLED"}

        for p in presets.values():
            if not prefs.check_valid_settings(p, type='INSTALL_SCRIPTS'):
                return {"CANCELLED"}

        install_scripts = self.update or not prefs.raas_scripts_installed or single
        install_blender = self.update or not prefs.raas_blender_installed
        if single:
            install_blender = self.with_blender

        for p in presets.values():
            cluster_name = p.cluster_name
            scripts_path = scripts_path_for_preset(p, prefs)
            blender_path = blender_path_for_preset(p, prefs)
            try:
                server = functions.call_get_server_from_type(cluster_name)

                if install_scripts:
                    # git clone into the scripts remote path of the preset
                    self.report({'INFO'}, "Install scripts on '%s' into %s" % (cluster_name, scripts_path))
                    cmd = functions.call_get_git_addon_command(prefs.raas_scripts_repository, prefs.raas_scripts_repository_branch, scripts_path)
                    if len(cmd) > 0:
                        raas_connection.ssh_command_sync(server, cmd, p)

                if install_blender:
                    # Download and unpack Blender into the Blender remote path of the preset
                    self.report({'INFO'}, "Install Blender on '%s' into %s" % (cluster_name, blender_path))
                    blender_link = blender_link_for_preset(p, prefs)
                    cmd = functions.call_get_blender_install_command(p, blender_link, blender_path)
                    if len(cmd) > 0:
                        raas_connection.ssh_command_sync(server, cmd, p)

                    # Cluster-specific patches (if any)
                    cmd = functions.call_get_blender_patch_command(p, blender_link, blender_path)
                    if len(cmd) > 0:
                        self.report({'INFO'}, "Apply patches on '%s'" % cluster_name)
                        raas_connection.ssh_command_sync(server, cmd, p)

            except Exception as e:
                import traceback
                traceback.print_exc()

                self.report({'ERROR'}, "Problem with %s on '%s': %s: %s" %
                            (self.bl_label, cluster_name, e.__class__, e))
                self.report({'ERROR'}, "Scripts could not be installed.")
                return {"CANCELLED"}

        if install_scripts and not single:  # the flags mean: installed on all clusters
            prefs.raas_scripts_installed = True
        if install_blender and not single:
            prefs.raas_blender_installed = True

        self.report({'INFO'}, "'%s' finished (%s)" % (self.bl_label, ', '.join(sorted({p.cluster_name for p in presets.values()}))))
        return {"FINISHED"}

##################################################################


def _install_dependencies(operator):
    """Install/upgrade pip and all python_dependencies (shared by install/update)."""
    try:
        install_pip()
        for dependency in python_dependencies:
            install_and_import_module(module_name=dependency.module,
                                      package_name=dependency.package,
                                      global_name=dependency.name)

    except (subprocess.CalledProcessError, ImportError) as err:
        operator.report({"ERROR"}, str(err))
        return {"CANCELLED"}

    preferences().dependencies_installed = True

    operator.report({'INFO'}, "'%s' finished" % (operator.bl_label))
    return {"FINISHED"}


class RAAS_OT_install_dependencies(Operator):
    bl_idname = 'raas.install_dependencies'
    bl_label = 'Install dependencies'
    bl_description = ("Downloads and installs the required python packages for this add-on. "
                      "Internet connection is required. Blender may have to be started with "
                      "elevated permissions in order to install the package")

    def execute(self, context):
        return _install_dependencies(self)


class RAAS_OT_update_dependencies(Operator):
    bl_idname = 'raas.update_dependencies'
    bl_label = 'Update dependencies'
    bl_description = ("Downloads and installs the required python packages for this add-on. "
                      "Internet connection is required. Blender may have to be started with "
                      "elevated permissions in order to install the package")

    def execute(self, context):
        return _install_dependencies(self)

##################################################


class RAAS_OT_NewClusterPreset(bpy.types.Operator):
    """Create a new cluster preset"""
    bl_idname = "pref.newcluster"
    bl_label = "Add a new cluster"

    def draw(self, context):
        pass  # nothing to draw (suppresses the automatic properties UI)

    def execute(self, context):
        addonprefs = preferences()
        addonprefs.cluster_presets.add()  # New preset
        addonprefs.cluster_presets_index = len(addonprefs.cluster_presets) - 1

        return {'FINISHED'}


class RAAS_OT_RemoveClusterPreset(bpy.types.Operator):
    """Removes a cluster preset"""
    bl_idname = "pref.removecluster"
    bl_label = ""

    index: bpy.props.IntProperty()

    def draw(self, context):
        pass  # nothing to draw (suppresses the automatic properties UI)

    def execute(self, context):
        addonprefs = preferences()
        if not 0 <= self.index < len(addonprefs.cluster_presets):
            return {'CANCELLED'}
        addonprefs.cluster_presets.remove(self.index)  # Remove this preset
        addonprefs.cluster_presets_index = max(0, min(self.index, len(addonprefs.cluster_presets) - 1))

        return {'FINISHED'}


def cluster_partition_settings_callback(self, context):
    """Returns a list partitions dynamically based on the cluster selected.

    Looks up raas_config.<Cluster>_partitions, e.g. raas_config.Barbora_partitions.

    Returns:
        _list_: _A list of cluster partitions._
    """
    tmp = [cl[0] for cl in raas_config.Cluster_items]
    if self.cluster_name not in tmp:
        return []
    else:
        return getattr(raas_config, "%s_partitions" % self.cluster_name.capitalize())


def blender_link_for_preset(preset, prefs):
    """Blender archive link used for a cluster preset: its own link, else the common one."""
    link = (getattr(preset, 'raas_blender_link', '') or '').strip()
    return link or prefs.raas_blender_link


def scripts_path_for_preset(preset, prefs=None):
    """Remote path of the scripts for a cluster preset: its own path, else the common one."""
    prefs = prefs or preferences()
    path = (getattr(preset, 'raas_scripts_remote_path', '') or '').strip() if preset is not None else ''
    return path or prefs.raas_scripts_remote_path


def blender_path_for_preset(preset, prefs=None):
    """Remote path of Blender for a cluster preset: its own path, else the common one."""
    prefs = prefs or preferences()
    path = (getattr(preset, 'raas_blender_remote_path', '') or '').strip() if preset is not None else ''
    return path or prefs.raas_blender_remote_path


def current_preset(context=None):
    """The cluster preset selected in the scene (None if there is none)."""
    context = context or bpy.context
    prefs = preferences()
    index = getattr(context.scene, 'raas_cluster_presets_index', -1)
    if 0 <= index < len(prefs.cluster_presets):
        return prefs.cluster_presets[index]
    return None


class ClusterPresets(bpy.types.PropertyGroup):
    """
        A property group of cluster presets. Each presets has the following properties:
        cluster_name, partition_name (queue), allocation_name, is_enabled, working_dir.
    """

    cluster_name: bpy.props.EnumProperty(
        name="Cluster",
        description="Select a cluster",
        items=raas_config.Cluster_items
    ) # type: ignore

    partition_name: bpy.props.EnumProperty(
        name="Partition/Queue",
        description="Select a partition/queue",
        items=cluster_partition_settings_callback
    ) # type: ignore

    allocation_name: bpy.props.StringProperty(
        name="Project",
        description="Project allocation name",
        default=""
    ) # type: ignore

    job_type : bpy.props.EnumProperty(
        items=raas_config.JobQueue_items,
        name="Type of Job (resources)"
    ) # type: ignore

    is_enabled: bpy.props.BoolProperty(
        name="Enabled",
        description="This settings is active",
        default=True
    ) # type: ignore

    working_dir: StringProperty(
        name='Project Dir',
        description='The PROJECT data storage is a central storage for projects/users data on IT4Innovations, e.g. /mnt/projX/OPEN-XX-XX, /mnt/projX/DD-XX-XX',
        default=''
    ) # type: ignore

    raas_da_username: StringProperty(
        name='Username',
        default=''
    ) # type: ignore

    raas_da_password: SecretProperty('raas_da_password', 'Password') # type: ignore

    raas_da_use_password: bpy.props.BoolProperty(
        name="Use Password",
        default=False
    ) # type: ignore

    raas_private_key_path: StringProperty(
        name='Private Key Path',
        description='Private Key Path',
        subtype='FILE_PATH',
        default=''
    ) # type: ignore

    raas_private_key_password: SecretProperty('raas_private_key_password', 'Key Passphrase') # type: ignore

    raas_use_2FA: bpy.props.BoolProperty(
        name="Use 2FA",
        default=False
    ) # type: ignore

    raas_ssh_library: EnumProperty(
        name='SSH Library',
        items=raas_config.ssh_library_items
    ) # type: ignore

    raas_blender_link: StringProperty(
        name='Blender Link',
        description='Optional link to the Blender archive (.tar.xz) for this cluster, e.g. a Linux ARM64 (aarch64) '
                    'build for JUPITER. Empty: the Blender link of "Install scripts and Blender" is used',
        default=''
    ) # type: ignore

    raas_scripts_remote_path: StringProperty(
        name='Scripts Remote Path',
        description='Optional path of the scripts on this cluster (the last directory name has to contain braas-hpc). '
                    'Empty: the scripts remote path of "Install scripts and Blender" is used',
        default=''
    ) # type: ignore

    raas_blender_remote_path: StringProperty(
        name='Blender Remote Path',
        description='Optional path of Blender on this cluster (the last directory name has to contain blender). '
                    'Empty: the Blender remote path of "Install scripts and Blender" is used',
        default=''
    ) # type: ignore

    # Persistent random ID of the preset; key of its in-memory secrets.
    secret_id: StringProperty(
        default='',
        options={'HIDDEN'}
    ) # type: ignore


class RAAS_OT_find_working_dir(Operator):
    """
        Goes through all cluster presets and for each finds the remote working directory.
    """
    bl_idname = 'raas.find_working_dir'
    bl_label = 'Find Working Dirs'
    bl_description = ("Find")

    def execute(self, context):
        # Only presets with a project and an empty Dir are looked up; a Dir set
        # by hand is kept. One failing preset does not stop the others.
        addonprefs = preferences()
        found, kept, failed = [], [], []
        for preset in addonprefs.cluster_presets:
            if preset.allocation_name == "":
                continue
            if len(preset.working_dir) != 0:
                kept.append(preset.cluster_name)
                continue
            if not addonprefs.check_valid_settings(preset, type='PROJECT_DIR'):
                failed.append(preset.cluster_name)
                continue
            try:
                context.scene.raas_config_functions.call_set_pid_dir(preset)  # sets the working_dir in the preset
                found.append(preset.cluster_name)
            except Exception as e:
                import traceback
                traceback.print_exc()
                failed.append(preset.cluster_name)
                self.report({'ERROR'}, "%s: %s" % (preset.cluster_name, e))

        msg = "'%s' finished" % self.bl_label
        if found:
            msg += "; found: " + ", ".join(found)
        if kept:
            msg += "; Dir already set (clear it to find it again): " + ", ".join(kept)
        if failed:
            msg += "; failed: " + ", ".join(failed)
        self.report({'WARNING'} if failed else {'INFO'}, msg)
        return {"FINISHED"}


class RAAS_OT_test_connection(Operator):
    """
        Goes through all cluster presets and for each tests the connection.
    """
    bl_idname = 'raas.test_connection'
    bl_label = 'Test Connections'
    bl_description = ("Test")

    def execute(self, context):
        try:
            # Get the cluster presets
            addonprefs = preferences()
            for preset in addonprefs.cluster_presets:
                # Test connection by running "hostname" on the login node
                if preset.is_enabled:
                    server = context.scene.raas_config_functions.call_get_server_from_type(preset.cluster_name.upper())
                    cmd = 'hostname'
                    res = raas_connection.ssh_command_sync(server, cmd, preset)
                    print("Test connection to %s: %s" % (preset.cluster_name, res.strip()))

        except Exception as e:
            import traceback
            traceback.print_exc()

            self.report({'ERROR'}, "Problem with %s: %s: %s" %
                        (self.bl_label, e.__class__, e))

        self.report({'INFO'}, "'%s' finished" % (self.bl_label))
        return {"FINISHED"}


# Properties that other add-ons add to the cluster presets, shown in their
# "Remote Paths": (property name, label)
PRESET_EXTRA_PATHS = [
    ('raas_interactive_scripts_remote_path', 'Interactive Scripts Path'),
]


def preferences_section(layout, idname, title, icon='NONE', default_closed=False, boxed=False):
    """A collapsible section of the preferences; returns its layout, None when closed.

    boxed: the section in a frame (subsections, e.g. the settings of the selected preset).
    """
    if boxed:
        layout = layout.box()
    if hasattr(layout, 'panel'):
        header, body = layout.panel(idname, default_closed=default_closed)
        header.label(text=title, icon=icon)
        return body
    box = layout.box()  # Blender without UILayout.panel
    box.label(text=title, icon=icon)
    return box


def _split_column(layout):
    """Column with the labels on the left and the values on the right (as Blender's preferences)."""
    col = layout.column()
    col.use_property_split = True
    col.use_property_decorate = False
    return col


class RAAS_UL_cluster_presets(bpy.types.UIList):
    """The cluster presets in the preferences: enabled, cluster, project, user, partition."""
    bl_idname = 'RAAS_UL_cluster_presets'

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        cluster = {c[0]: c[1] for c in raas_config.Cluster_items}.get(item.cluster_name, item.cluster_name)
        row = layout.row(align=True)
        row.prop(item, "is_enabled", text="")
        split = row.split(factor=0.25)
        split.label(text=cluster)
        split = split.split(factor=0.4)
        split.label(text=item.allocation_name or '(no project)')
        split = split.split(factor=0.5)
        split.label(text=item.raas_da_username or '(no user)')
        split.label(text=item.partition_name, icon='ERROR' if not item.working_dir or not item.allocation_name else 'NONE')


class RaasPreferences(AddonPreferences):
    """Preferences of the BRaaS-HPC add-on (stored in the user preferences)."""
    bl_idname = ADDON_NAME

    error_message: StringProperty(
        name='Error Message',
        default='',
        options={'HIDDEN', 'SKIP_SAVE'}
    ) # type: ignore

    ok_message: StringProperty(
        name='Message',
        default='',
        options={'HIDDEN', 'SKIP_SAVE'}
    ) # type: ignore

    show_ssh_gen: BoolProperty(
        default=False
    ) # type: ignore

    # Credentials for the (legacy) REST server, see RaasAuthValidate.
    raas_username: StringProperty(
        name='Username',
        description='Username to access the server',
        default=''
    ) # type: ignore

    raas_password: SecretProperty('raas_password', 'Password', 'Password to access the server') # type: ignore

    ## Cluster presets (one per cluster/project/account)
    cluster_presets: bpy.props.CollectionProperty(type=ClusterPresets)

    # Preset selected in the list of the preferences (not the preset of the scene)
    cluster_presets_index: IntProperty(
        name='Selected Preset',
        default=0,
        min=0,
        options={'SKIP_SAVE'}
    ) # type: ignore

    raas_working_dir: StringProperty(
        name='Project Dir',
        description='The PROJECT data storage is a central storage for projects/users data on IT4Innovations, e.g. /mnt/projX/OPEN-XX-XX, /mnt/projX/DD-XX-XX',
        default=''
    ) # type: ignore

    raas_pid_name: StringProperty(
        name='Project ID',
        description='Computing resource allocated by the project allocation committee to the primary investigator, e.g. OPEN-XX-XX, DD-XX-XX',
        default=''
    ) # type: ignore

    raas_pid_queue: StringProperty(
        name='Project Queue',
        description='The queue for running the job on the cluster, e.g. qcpu, qgpu',
        default='qcpu'
    ) # type: ignore

    raas_pid_dir: StringProperty(
        name='Project Dir',
        description='The PROJECT data storage is a central storage for projects/users data on IT4Innovations, e.g. /mnt/projX/OPEN-XX-XX, /mnt/projX/DD-XX-XX',
        default=''
    ) # type: ignore

    #############################################################

    raas_job_storage_path: StringProperty(
        name='Local Storage Path',
        description='Path where to store job files',
        subtype='DIR_PATH',
        default=tempfile.gettempdir()
    ) # type: ignore

    dependencies_installed: BoolProperty(
        default=False
    ) # type: ignore

    raas_account_type: EnumProperty(
        name='Account Type',
        items=raas_config.account_types_items
    ) # type: ignore

    raas_project_group: StringProperty(
        name='Working Group',
        default=''
    ) # type: ignore

    # Settings of the SSH key generator (RAAS_OT_generate_sshkey/upload_sshkey)
    raas_gen_private_key_path: StringProperty(
        name='Gen. Private Key Path',
        description='Gen. Private Key Path',
        subtype='FILE_PATH',
        default=''
    ) # type: ignore

    raas_gen_public_key_path: StringProperty(
        name='Gen. Public Key Path',
        description='Gen. Public Key Path',
        subtype='FILE_PATH',
        default=''
    ) # type: ignore

    # Installation of the scripts repository and Blender on the clusters
    raas_scripts_repository: StringProperty(
        name='Repository',
        default='https://github.com/It4innovations/braas-hpc.git'
    ) # type: ignore

    raas_scripts_repository_branch: StringProperty(
        name='Branch',
        default='main'
    ) # type: ignore

    raas_blender_link: StringProperty(
        name='Link',
        default='https://ftp.nluug.nl/pub/graphics/blender/release/Blender5.2/blender-5.2.5-linux-x64.tar.xz'
    ) # type: ignore

    raas_scripts_installed: BoolProperty(
        default=False
    ) # type: ignore

    raas_scripts_remote_path: StringProperty(
        default='~/braas-hpc'
    ) # type: ignore

    raas_blender_installed: BoolProperty(
        default=False
    ) # type: ignore

    raas_blender_remote_path: StringProperty(
        default='~/blender'
    ) # type: ignore

    raas_gen_username: StringProperty(
        name='Username',
        default=''
    ) # type: ignore

    raas_gen_password: SecretProperty('raas_gen_password', 'Key Passphrase') # type: ignore

    def check_valid_settings(self, cl, type='NONE'):
        """Check the preset cl and the global settings; show an error popup if invalid.

        type: 'PROJECT_DIR', 'INSTALL_SCRIPTS' or 'INSTALL_BLENDER' skip the
        checks that require installed scripts/Blender; 'NONE' checks everything.
        """
        if cl.raas_ssh_library == 'ASYNCSSH' or cl.raas_ssh_library == 'PARAMIKO':
            if len(cl.raas_da_username) == 0:
                show_message_box(
                    message='Username is not set in preferences', icon='ERROR')
                return False

            if (not cl.raas_da_use_password and raas_config.one_time_password(cl.cluster_name) is None
                    and len(cl.raas_private_key_path) == 0):
                show_message_box(
                    message='Private Key File is not set in preferences', icon='ERROR')
                return False

        if not self.raas_scripts_installed and type != 'PROJECT_DIR' and type != 'INSTALL_SCRIPTS' and type != 'INSTALL_BLENDER':
            show_message_box(
                message='Scripts are not installed', icon='ERROR')
            return False

        if type != 'PROJECT_DIR' and not raas_connection.valid_remote_install_path(scripts_path_for_preset(cl, self), 'braas-hpc'):
            show_message_box(
                message='Scripts remote path of %s is not valid (e.g. ~/braas-hpc; the last directory name has to contain braas-hpc)' % cl.cluster_name, icon='ERROR')
            return False

        if len(self.raas_scripts_repository) == 0 or len(self.raas_scripts_repository_branch) == 0:
            show_message_box(
                message='Git repository is not set in preferences', icon='ERROR')
            return False

        if not self.raas_blender_installed and type != 'PROJECT_DIR' and type != 'INSTALL_SCRIPTS' and type != 'INSTALL_BLENDER':
            show_message_box(
                message='Blender is not installed', icon='ERROR')
            return False

        if type != 'PROJECT_DIR' and not raas_connection.valid_remote_install_path(blender_path_for_preset(cl, self), 'blender'):
            show_message_box(
                message='Blender remote path of %s is not valid (e.g. ~/blender; the last directory name has to contain blender)' % cl.cluster_name, icon='ERROR')
            return False

        if len(self.raas_blender_link) == 0:
            show_message_box(
                message='Link to Blender is not set in preferences', icon='ERROR')
            return False

        if not self.dependencies_installed:
            show_message_box(
                message='Dependencies are not installed', icon='ERROR')
            return False

        if not self.raas_job_storage_path and type != 'PROJECT_DIR' and type != 'INSTALL_SCRIPTS' and type != 'INSTALL_BLENDER':
            show_message_box(
                message='Local Storage Path is not set in preferences', icon='ERROR')
            return False

        return True

    def check_valid_settings_gen(self, type='NONE'):
        """Check the SSH key generator settings (type='GENERATE' allows empty key paths)."""
        if not self.dependencies_installed:
            show_message_box(
                message='Dependencies are not installed', icon='ERROR')
            return False

        if len(self.raas_gen_username) == 0:
            show_message_box(
                message='Username is not set in the generate SSH keys section', icon='ERROR')
            return False

        if len(self.raas_gen_public_key_path) == 0 and type != 'GENERATE':
            show_message_box(
                message='Public Key File is not set in the generate SSH keys section', icon='ERROR')
            return False

        if len(self.raas_gen_private_key_path) == 0 and type != 'GENERATE':
            show_message_box(
                message='Private Key File is not set in the generate SSH keys section', icon='ERROR')
            return False

        if len(self.raas_gen_password) == 0:
            show_message_box(
                message='Key Passphrase is not set in the generate SSH keys section', icon='ERROR')
            return False

        return True

    def reset_messages(self):
        """Clear the status messages shown in the preferences."""
        self.ok_message = ''
        self.error_message = ''

    def draw(self, context):
        layout = self.layout
        self._draw_general(layout)
        self._draw_clusters(layout, context)
        self._draw_installation(layout)

    def _draw_general(self, layout):
        body = preferences_section(layout, "braas_hpc_general", "General", 'PREFERENCES')
        if body is None:
            return
        row = body.row()
        if self.dependencies_installed:
            row.label(text="Python dependencies are installed", icon='CHECKMARK')
            row.operator(RAAS_OT_update_dependencies.bl_idname, icon='FILE_REFRESH')
        else:
            row.alert = True
            row.label(text="Python dependencies are not installed", icon='ERROR')
            row.operator(RAAS_OT_install_dependencies.bl_idname, icon='IMPORT')

        col = _split_column(body)
        row = col.row(align=True)
        row.prop(self, 'raas_job_storage_path', text='Local Storage Path')
        row.operator('raas.explore_file_path', text='', icon='DISK_DRIVE').path = self.raas_job_storage_path
        col.prop(self, 'raas_project_group', text='Working Group')

    def _draw_clusters(self, layout, context):
        body = preferences_section(layout, "braas_hpc_clusters", "Clusters", 'NETWORK_DRIVE')
        if body is None:
            return

        # A preset without project and working dir cannot be used.
        for preset in self.cluster_presets:
            if preset.is_enabled and (preset.working_dir == '' or preset.allocation_name == ''):
                preset.is_enabled = False

        row = body.row()
        row.template_list(RAAS_UL_cluster_presets.bl_idname, "", self, "cluster_presets",
                          self, "cluster_presets_index", rows=4)
        col = row.column(align=True)
        col.operator(RAAS_OT_NewClusterPreset.bl_idname, text="", icon='ADD')
        remove = col.operator(RAAS_OT_RemoveClusterPreset.bl_idname, text="", icon='REMOVE')
        remove.index = self.cluster_presets_index

        row = body.row(align=True)
        row.enabled = len(self.cluster_presets) > 0
        row.operator(RAAS_OT_test_connection.bl_idname, icon='LINKED')
        row.operator(RAAS_OT_find_working_dir.bl_idname, icon='VIEWZOOM')

        if not 0 <= self.cluster_presets_index < len(self.cluster_presets):
            body.label(text="Add a cluster preset (+) or select one", icon='INFO')
            return
        preset = self.cluster_presets[self.cluster_presets_index]

        body.separator()
        cluster = {c[0]: c[1] for c in raas_config.Cluster_items}.get(preset.cluster_name, preset.cluster_name)
        details = ', '.join(v for v in (preset.allocation_name, preset.raas_da_username) if v)
        body.label(text='Selected preset: %s%s' % (cluster, ' (%s)' % details if details else ''), icon='TOOL_SETTINGS')

        # Cluster and project
        sub = preferences_section(body, "braas_hpc_preset_cluster", "Cluster and Project", 'WORLD', boxed=True)
        if sub is not None:
            col = _split_column(sub)
            col.prop(preset, "cluster_name")
            col.prop(preset, "partition_name")
            col.prop(preset, "job_type")
            col.separator()
            col.prop(preset, "allocation_name")
            col.prop(preset, "working_dir", text='Project Dir')
            col.prop(preset, "is_enabled")
            if preset.working_dir == '' or preset.allocation_name == '':
                info = sub.column(align=True)
                info.alert = True
                info.label(text="Project and Project Dir are needed to enable the preset", icon='ERROR')
                info.label(text="(Find Working Dirs fills an empty Project Dir)", icon='BLANK1')

        # Login
        sub = preferences_section(body, "braas_hpc_preset_login", "Login", 'LOCKED', boxed=True)
        if sub is not None:
            col = _split_column(sub)
            col.prop(preset, "raas_da_username")
            col.prop(preset, "raas_ssh_library")
            col.prop(preset, "raas_da_use_password")
            if preset.raas_da_use_password:
                col.prop(preset, "raas_da_password")
            else:
                col.prop(preset, "raas_private_key_path")
                col.prop(preset, "raas_private_key_password")
            col.prop(preset, "raas_use_2FA")
            notes = sub.column(align=True)
            code_name = raas_config.two_factor_prompt(preset.cluster_name)
            if code_name:
                notes.label(text='Login needs the %s (asked at connection; Paramiko or AsyncSSH)' % code_name, icon='INFO')
            otp_name = raas_config.one_time_password(preset.cluster_name)
            if otp_name:
                notes.label(text='Password = %s (asked at every connection; Paramiko or AsyncSSH)' % otp_name, icon='INFO')
            notes.label(text=SECRET_NOTE, icon='INFO')

        # Own remote paths of the preset
        sub = preferences_section(body, "braas_hpc_preset_paths", "Remote Paths (optional)", 'FILE_FOLDER',
                                  default_closed=True, boxed=True)
        if sub is not None:
            col = _split_column(sub)
            col.prop(preset, "raas_scripts_remote_path", text='Scripts Remote Path')
            col.prop(preset, "raas_blender_remote_path", text='Blender Remote Path')
            col.prop(preset, "raas_blender_link", text='Blender Link')
            # Settings of other add-ons for this preset (e.g. BRaaS-HPC-Interactive)
            for prop_name, text in PRESET_EXTRA_PATHS:
                if hasattr(preset, prop_name):
                    col.prop(preset, prop_name, text=text)
            sub.label(text='Empty: the common setting of "Installation on the Clusters"', icon='INFO')
            row = sub.row(align=True)
            op = row.operator(RAAS_OT_install_scripts.bl_idname, icon='IMPORT', text='Install Scripts on this Cluster')
            op.preset_index = self.cluster_presets_index
            op.with_blender = False
            op = row.operator(RAAS_OT_install_scripts.bl_idname, icon='BLENDER', text='Scripts and Blender')
            op.preset_index = self.cluster_presets_index
            op.with_blender = True
            if preset.cluster_name == 'JUPITER' and not preset.raas_blender_link:
                warn = sub.row()
                warn.alert = True
                warn.label(text='JUPITER nodes are ARM (aarch64): set a Blender Link to a Linux ARM64 build', icon='ERROR')

    def _draw_installation(self, layout):
        body = preferences_section(layout, "braas_hpc_install", "Installation on the Clusters", 'IMPORT')
        if body is None:
            return
        col = _split_column(body)
        row = col.row(align=True)
        row.prop(self, 'raas_scripts_repository', text='Scripts Repository')
        row.prop(self, 'raas_scripts_repository_branch', text='')
        col.prop(self, 'raas_scripts_remote_path', text='Scripts Remote Path')
        col.separator()
        col.prop(self, 'raas_blender_link', text='Blender Link')
        col.prop(self, 'raas_blender_remote_path', text='Blender Remote Path')
        col.separator()
        col.prop(self, 'raas_scripts_installed', text='Scripts Installed')
        col.prop(self, 'raas_blender_installed', text='Blender Installed')
        body.label(text='Paths and link apply to all clusters; a cluster preset can set its own (Remote Paths)', icon='INFO')

        if not self.raas_scripts_installed or not self.raas_blender_installed:
            row = body.row()
            row.alert = True
            row.label(text='Scripts and Blender are not installed (or set Installed after a manual installation)', icon='ERROR')
            body.operator(RAAS_OT_install_scripts.bl_idname, icon='IMPORT',
                          text="Install Scripts and Blender on the Clusters")
        else:
            body.operator(RAAS_OT_install_scripts.bl_idname, icon='FILE_REFRESH',
                          text="Update Scripts and Blender on the Clusters").update = True

def ctx_preferences():
    """Returns bpy.context.preferences."""
    return bpy.context.preferences


def preferences() -> RaasPreferences:
    """Return the preferences of this add-on."""
    return ctx_preferences().addons[ADDON_NAME].preferences


class RaasAuthValidate(async_loop.AsyncModalOperatorMixin, Operator):
    """Validate the REST server credentials by requesting an authentication token"""
    bl_idname = 'raas_auth.validate'
    bl_label = 'Validate'

    async def async_execute(self, context):
        addon_prefs = preferences()
        addon_prefs.reset_messages()

        try:
            resp = await raas_server.get_token(addon_prefs.raas_username, addon_prefs.raas_password)
        except:
            resp = None

        # A valid token is a UUID (36 characters).
        if resp and len(resp) == 36:
            addon_prefs.ok_message = 'Authentication token is valid.'
        else:
            addon_prefs.error_message = 'Authentication token is not valid!'

        self.quit()


def register():
    """register."""

    # Secrets saved in the preferences by older versions (read before
    # RaasPreferences hides them behind its in-memory properties).
    try:
        legacy_secrets = _take_legacy_preferences_secrets()
    except Exception as e:
        log.warning('Unable to read saved passwords from the preferences: %s', e)
        legacy_secrets = {}

    bpy.utils.register_class(ClusterPresets)
    bpy.utils.register_class(RAAS_UL_cluster_presets)
    bpy.utils.register_class(RaasPreferences)
    bpy.utils.register_class(RaasAuthValidate)
    bpy.utils.register_class(RAAS_OT_install_dependencies)
    bpy.utils.register_class(RAAS_OT_update_dependencies)
    bpy.utils.register_class(RAAS_OT_generate_sshkey)
    bpy.utils.register_class(RAAS_OT_upload_sshkey)
    bpy.utils.register_class(RAAS_OT_NewClusterPreset)
    bpy.utils.register_class(RAAS_OT_RemoveClusterPreset)
    bpy.utils.register_class(RAAS_OT_find_working_dir)
    bpy.utils.register_class(RAAS_OT_test_connection)
    bpy.utils.register_class(RAAS_OT_install_scripts)

    # Detect whether the Python dependencies are already installed.
    try:
        for dependency in python_dependencies:
            import_module(module_name=dependency.module,
                          global_name=dependency.name)

        preferences().dependencies_installed = True
    except ModuleNotFoundError:
        preferences().dependencies_installed = False

    # Never keep passwords in userpref.blend (saved by older versions).
    try:
        _remove_stored_secrets(legacy_secrets)
    except Exception as e:
        log.warning('Unable to remove saved passwords from the preferences: %s', e)


def unregister():
    """unregister."""

    bpy.utils.unregister_class(ClusterPresets)
    bpy.utils.unregister_class(RAAS_UL_cluster_presets)
    bpy.utils.unregister_class(RaasAuthValidate)
    bpy.utils.unregister_class(RaasPreferences)
    bpy.utils.unregister_class(RAAS_OT_install_dependencies)
    bpy.utils.unregister_class(RAAS_OT_update_dependencies)
    bpy.utils.unregister_class(RAAS_OT_generate_sshkey)
    bpy.utils.unregister_class(RAAS_OT_upload_sshkey)
    bpy.utils.unregister_class(RAAS_OT_NewClusterPreset)
    bpy.utils.unregister_class(RAAS_OT_RemoveClusterPreset)
    bpy.utils.unregister_class(RAAS_OT_find_working_dir)
    bpy.utils.unregister_class(RAAS_OT_test_connection)
    bpy.utils.unregister_class(RAAS_OT_install_scripts)
