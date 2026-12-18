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
from bpy.props import StringProperty, EnumProperty, BoolProperty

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

    def execute(self, context):
        prefs = preferences()
        functions = context.scene.raas_config_functions

        # Every enabled preset with its own cluster, user or install paths (presets that differ
        # only in project, partition etc. share one installation)
        presets = {}
        for p in prefs.cluster_presets:
            if not p.is_enabled:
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

        install_scripts = self.update or not prefs.raas_scripts_installed
        install_blender = self.update or not prefs.raas_blender_installed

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

        if install_scripts:
            prefs.raas_scripts_installed = True
        if install_blender:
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
        addonprefs.cluster_presets.remove(self.index)  # Remove this preset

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

        # --- Cluster presets
        box = layout.box()

        raas_pid = box.split(**factor(1.0), align=True)
        pid_box = raas_pid.row(align=True)
        pid_box.label(text='Cluster settings:')

        raas_pid = box.split(**factor(1.0), align=True)
        pid_box = raas_pid.row(align=True)
        pid_box.operator("pref.newcluster", icon="ADD")

        for idx, preset in enumerate(self.cluster_presets):
            # A preset without project and working dir cannot be used.
            if preset.working_dir == '' or preset.allocation_name == '':
                preset.is_enabled = False
            box_row = box.box()
            raas_pid = box_row.split(**factor(1.0), align=True)
            pid_box = raas_pid.column(align=True)
            pid_box.prop(preset, "cluster_name")
            pid_box.prop(preset, "partition_name")
            pid_box.prop(preset, "job_type")

            raas_pid = box_row.split(**factor(1.0), align=True)
            pid_box = raas_pid.column(align=True)
            pid_box.prop(preset, "raas_da_username")

            rep_split = box_row.split(**factor(0.25), align=True)
            rep_split.label(text='Use Password:')
            rep_box1 = rep_split.row(align=True)
            rep_box = rep_box1.row(align=True)
            rep_box.prop(preset, 'raas_da_use_password', text='')

            rep_split = box_row.split(**factor(0.25), align=True)
            rep_split.label(text='Use 2FA:')
            rep_box1 = rep_split.row(align=True)
            rep_box = rep_box1.row(align=True)
            rep_box.prop(preset, 'raas_use_2FA', text='')

            # Password or private key authentication
            if preset.raas_da_use_password:
                pid_box.prop(preset, "raas_da_password")
            else:
                pid_box.prop(preset, "raas_private_key_path")
                pid_box.prop(preset, "raas_private_key_password")
            pid_box.label(text=SECRET_NOTE, icon='INFO')

            raas_pid = box_row.split(**factor(1.0), align=True)
            pid_box = raas_pid.column(align=True)
            pid_box.prop(preset, "raas_ssh_library")
            pid_box.prop(preset, "raas_blender_link", text='Blender Link (optional)')
            pid_box.prop(preset, "raas_scripts_remote_path", text='Scripts Remote Path (optional)')
            pid_box.prop(preset, "raas_blender_remote_path", text='Blender Remote Path (optional)')

            code_name = raas_config.two_factor_prompt(preset.cluster_name)
            if code_name:
                pid_box.label(text='Login needs the %s (asked at connection; Paramiko or AsyncSSH)' % code_name, icon='INFO')
            otp_name = raas_config.one_time_password(preset.cluster_name)
            if otp_name:
                pid_box.label(text='Password = %s (asked at every connection; Paramiko or AsyncSSH)' % otp_name, icon='INFO')
            if preset.cluster_name == 'JUPITER' and not preset.raas_blender_link:
                pid_box.label(text='JUPITER nodes are ARM (aarch64): set a Blender Link to a Linux ARM64 build', icon='ERROR')

            raas_pid = box_row.split(**factor(1.0), align=True)
            pid_box = raas_pid.column(align=True)
            pid_box.prop(preset, "allocation_name")
            pid_box.prop(preset, "working_dir", text='Dir')
            pid_box.prop(preset, "is_enabled")
            pid_box.operator("pref.removecluster", icon="CANCEL").index = idx

        if len(self.cluster_presets) > 0:
            raas_pid = box.split(**factor(1.0), align=True)
            pid_box = raas_pid.column(align=True)
            pid_box.operator(RAAS_OT_find_working_dir.bl_idname, icon="CONSOLE")
            pid_box.operator(RAAS_OT_test_connection.bl_idname, icon="CONSOLE")

        # --- Local settings
        box = layout.box()

        raas_box = box.column()
        path_split = raas_box.split(**factor(0.25), align=True)
        path_split.label(text='Local Storage Path:')
        path_box = path_split.row(align=True)
        path_box.prop(self, 'raas_job_storage_path', text='')
        props = path_box.operator(
            'raas.explore_file_path', text='', icon='DISK_DRIVE')
        props.path = self.raas_job_storage_path

        raas_pgroup = box.split(**factor(0.25), align=True)
        raas_pgroup.label(text='Working Group:')
        pgroup_box = raas_pgroup.row(align=True)
        pgroup_box.prop(self, 'raas_project_group', text='')

        # --- Python dependencies
        boxD = layout.box()
        boxD.label(text='Blender dependencies:')

        dependencies_installed = preferences().dependencies_installed
        if not dependencies_installed:
            boxD.label(text='Dependencies are not installed', icon='ERROR')

        if not dependencies_installed:
            boxD.operator(RAAS_OT_install_dependencies.bl_idname,
                          icon="CONSOLE")
        else:
            boxD.operator(RAAS_OT_update_dependencies.bl_idname,
                          icon="CONSOLE")

        # --- Installation of scripts and Blender on the clusters
        box = layout.box()

        boxG = box.box()
        boxG.label(text='Install scripts and Blender:')
        rep_split = boxG.split(**factor(0.25), align=True)
        rep_split.label(text='Git Repository (Scripts):')
        rep_box1 = rep_split.row(align=True)
        rep_box = rep_box1.row(align=True)
        rep_box.prop(self, 'raas_scripts_repository', text='')
        rep_box = rep_box1.row(align=True)
        rep_box.prop(self, 'raas_scripts_repository_branch', text='')

        boxG.label(text='Remote paths and Blender link apply to all clusters; a cluster preset can set its own', icon='INFO')
        rep_split = boxG.split(**factor(0.25), align=True)
        rep_split.label(text='Scripts remote path:')
        rep_box1 = rep_split.row(align=True)
        rep_box = rep_box1.row(align=True)
        rep_box.prop(self, 'raas_scripts_remote_path', text='')

        rep_split = boxG.split(**factor(0.25), align=True)
        rep_split.label(text='Scripts already installed:')
        rep_box1 = rep_split.row(align=True)
        rep_box = rep_box1.row(align=True)
        rep_box.prop(self, 'raas_scripts_installed', text='')

        rep_split = boxG.split(**factor(0.25), align=True)
        rep_split.label(text='Link (Blender):')
        rep_box1 = rep_split.row(align=True)
        rep_box = rep_box1.row(align=True)
        rep_box.prop(self, 'raas_blender_link', text='')

        rep_split = boxG.split(**factor(0.25), align=True)
        rep_split.label(text='Blender remote path:')
        rep_box1 = rep_split.row(align=True)
        rep_box = rep_box1.row(align=True)
        rep_box.prop(self, 'raas_blender_remote_path', text='')

        rep_split = boxG.split(**factor(0.25), align=True)
        rep_split.label(text='Blender already installed:')
        rep_box1 = rep_split.row(align=True)
        rep_box = rep_box1.row(align=True)
        rep_box.prop(self, 'raas_blender_installed', text='')

        if not self.raas_scripts_installed or not self.raas_blender_installed:
            boxG.label(text='Blender/Scripts are not installed', icon='ERROR')
            boxG.operator(RAAS_OT_install_scripts.bl_idname,
                            icon="CONSOLE", text="Install scripts and Blender on the cluster(s)")
        else:
            boxG.operator(RAAS_OT_install_scripts.bl_idname,
                            icon="CONSOLE", text="Update scripts and Blender on the cluster(s)").update = True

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
