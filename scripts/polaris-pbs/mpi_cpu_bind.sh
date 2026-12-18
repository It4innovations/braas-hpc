#!/bin/bash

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

NODEID=$(hostname -s)
echo "Process $PMI_RANK on node $NODEID, Using CPU"

# Blender installation directory ("Blender remote path" in the add-on
# preferences); default ~/blender if the job does not define it.
blender_remote_path="${blender_remote_path:-${HOME}/blender}"
# Values from the add-on are passed literally, so expand a leading "~/" here.
blender_remote_path="${blender_remote_path/#\~\//${HOME}/}"

# Check if running in animation mode (BLEND_FILE is set)
if [ -n "$BLEND_FILE" ]; then
  # Calculate frame based on MPI rank
  FRAME=$(( $PMI_RANK + ${frame_start} ))
  FRAME_CMD="-s ${FRAME} -e ${frame_end} -j ${max_jobs} -a"
  
  # Set log files for this frame
  LOG=${LOG_DIR}/${FRAME}.log
  ERR=${LOG_DIR}/${FRAME}.err
  
  # Execute blender for this frame
  # ${blender_remote_path}/blender --factory-startup --enable-autoexec -noaudio --background ${IN_DIR}/${BLEND_FILE} -E CYCLES -P ${SCRIPT_DIR}/use_gpu.py --render-output ${OUT_DIR}/###### ${FRAME_CMD} >> ${LOG} 2>> ${ERR}
  "${blender_remote_path}/blender" --factory-startup --enable-autoexec -noaudio --background "${IN_DIR}/${BLEND_FILE}" -E CYCLES --python-expr "import bpy; [(setattr(s.cycles, 'device', 'CPU'), setattr(s.render, 'compositor_device', 'CPU')) for s in bpy.data.scenes]" --render-output "${OUT_DIR}/######" ${FRAME_CMD} >> "${LOG}" 2>> "${ERR}"

  echo "Process $PMI_RANK on node $NODEID, Using CPU" >> "${LOG}" 2>> "${ERR}"
else
  # Original behavior: execute passed command
  "$@"
fi