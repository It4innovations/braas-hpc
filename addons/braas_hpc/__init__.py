# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
# General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.

# (c) IT4Innovations, VSB-TUO

"""BRaaS-HPC: Blender Rendering-as-a-Service on HPC clusters.

The add-on submits Cycles render jobs from Blender to HPC clusters (Slurm/PBS)
over SSH, monitors them and downloads the rendered results.

Modules:
    async_loop      - asyncio event loop integrated with Blender's modal operators
    raas_pref       - add-on preferences (cluster presets, SSH settings, installation)
    raas_render     - UI panels, operators and job property groups
    raas_jobs       - building job specifications and scheduler commands
    raas_connection - SSH/SCP transfers and remote command execution
    raas_config     - per-cluster configuration (partitions, scripts, node types)
    raas_server     - JSON helpers and request utilities
"""

bl_info = {
    "name" : "BRaaS-HPC",
    "author" : "Milan Jaros, Petr Strakos, Marta Jaros, Lubomir Riha",
    "description" : "Rendering-as-a-service for Blender on HPC",
    "blender" : (5, 2, 0),
    "version" : (5, 2, 0),
    "location" : "Addon Preferences panel",
    "doc_url" : "https://github.com/It4innovations/braas-hpc/",
    "category" : "System",
}

import logging

log = logging.getLogger(__name__)

def register():
    """Late-loads and registers the Blender-dependent submodules.

    Submodules are imported here (not at module level) so that the package can
    be imported without Blender's bpy module, e.g. by tooling.
    """

    from . import async_loop
    from . import raas_pref
    from . import raas_render

    async_loop.setup_asyncio_executor()
    async_loop.register()

    raas_pref.register()
    raas_render.register()


def unregister():
    """Unregisters the submodules; a RuntimeError from classes that are
    already unregistered is ignored."""

    from . import async_loop
    from . import raas_pref
    from . import raas_render

    try:
        async_loop.unregister()
        raas_pref.unregister()
        raas_render.unregister()
    except RuntimeError:
        pass

