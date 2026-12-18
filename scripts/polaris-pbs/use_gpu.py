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

import bpy

# Cycles compute backend used on this cluster (CUDA, HIP, SYCL, ...).
DEVICE_TYPE = 'CUDA'

# Enable only the GPU devices of the selected backend.
cpref = bpy.context.preferences.addons['cycles'].preferences
cpref.compute_device_type = DEVICE_TYPE
cpref.get_devices()
for device in cpref.devices:
    device.use = device.type == DEVICE_TYPE
    if device.use:
        print("Device used: ", device.name)

for scene in bpy.data.scenes:
    # Force Cycles rendering on the GPU.
    scene.cycles.device = 'GPU'
    # Blender 5.2+ crashes on cluster nodes when the compositor runs on the GPU
    # in background mode, so always run the compositor on the CPU.
    if hasattr(scene.render, 'compositor_device'):
        scene.render.compositor_device = 'CPU'
