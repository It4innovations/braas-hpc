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

set +e
###############################################
# Directory with the helper scripts (use_gpu.py, ...). The add-on exports
# scripts_dir, because sbatch runs a copy of this script from the Slurm spool
# directory; without it, fall back to the directory of this script.
SCRIPT_DIR="${scripts_dir:-$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &>/dev/null && pwd )}"
# Values from the add-on are passed literally, so expand a leading "~/" here.
SCRIPT_DIR="${SCRIPT_DIR/#\~\//${HOME}/}"
###############################################
# Blender installation directory ("Blender remote path" in the add-on
# preferences); default ~/blender if the job does not define it.
blender_remote_path="${blender_remote_path:-${HOME}/blender}"
# Values from the add-on are passed literally, so expand a leading "~/" here.
blender_remote_path="${blender_remote_path/#\~\//${HOME}/}"
###############################################
BLEND_FILE="$*"
# Values from the add-on are passed literally, so expand a leading "~/" here.
work_dir="${work_dir/#\~\//${HOME}/}"
###############################################
if [ "${frame_start}" == "${frame_end}" ]; then
  FRAME=${frame_start}
  FRAME_CMD="--render-frame ${FRAME}"
else
  FRAME=$(( ( ${SLURM_ARRAY_TASK_ID} - 1 ) + ${frame_start} ))
  FRAME_CMD="-s ${FRAME} -e ${frame_end} -j ${max_jobs} -a"
fi
###############################################
if [ ${#job_arrays} -ge 1  ]; then
  FRAME=${SLURM_ARRAY_TASK_ID}
  FRAME_CMD="--render-frame ${FRAME}"
fi
###############################################
if [ ${#work_dir} -ge 1  ]; then
  cd "${work_dir}"
  mkdir -p job
  cd job

  if [ "${frame_start}" == "${FRAME}" ]; then  
    sacct --format=JobID%20,Jobname%50,state,Submit,start,end -j ${SLURM_JOBID} | grep -v "\." > "${work_dir}.job"
  fi  
fi
###############################################
ROOT_DIR=${PWD}/../

LOG_DIR=${ROOT_DIR}/log
IN_DIR=${ROOT_DIR}/in
OUT_DIR=${ROOT_DIR}/out
CACHE_DIR=${ROOT_DIR}/cache

LOG=${LOG_DIR}/${FRAME}.log
ERR=${LOG_DIR}/${FRAME}.err

###############################################

mkdir -p "${LOG_DIR}"
mkdir -p "${IN_DIR}"
mkdir -p "${OUT_DIR}"
mkdir -p "${CACHE_DIR}"

###############################################

# GPU environment (LUMI-G, AMD MI250X = gfx90a), verified 2026-12 on LUMI.
# Blender uses the HIP runtime (libamdhip64.so.6) from ROCm 6.x; hipcc is
# needed when Cycles compiles the HIP kernels for gfx90a at runtime.
ml LUMI/25.03
ml partition/G
ml rocm/6.3.4
ml PrgEnv-gnu/8.6.0
ml craype-accel-amd-gfx90a

###############################################
# !uses a hard-coded blender version! 
#echo ${blender_remote_path}/blender --factory-startup --enable-autoexec -noaudio --background ${IN_DIR}/${BLEND_FILE} -E CYCLES -P ${SCRIPT_DIR}/use_gpu.py --render-output ${OUT_DIR}/###### ${FRAME_CMD}  >> ${LOG} 2>> ${ERR}
"${blender_remote_path}/blender" --factory-startup --enable-autoexec -noaudio --background "${IN_DIR}/${BLEND_FILE}" -E CYCLES -P "${SCRIPT_DIR}/use_gpu.py" --render-output "${OUT_DIR}/######" ${FRAME_CMD}  >> "${LOG}" 2>> "${ERR}"