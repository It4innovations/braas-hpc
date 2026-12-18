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
BLEND_FILE="$*"
# Values from the add-on are passed literally, so expand a leading "~/" here.
work_dir="${work_dir/#\~\//${HOME}/}"
###############################################
if [ ${#work_dir} -ge 1  ]; then
  cd "${work_dir}"
  mkdir -p job
  cd job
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
# if [ ${#work_dir} -ge 1  ]; then
#   sacct --format=JobID%20,Jobname%50,state,Submit,start,end -j ${depends_on##* } > ${work_dir}.job
# fi

if [ ${#work_dir} -ge 1  ]; then
  if [ ${#depends_on} -ge 1  ]; then
    qstat -fx ${depends_on} > "${work_dir}.job"
    echo '   ' ftime = $(date) >> "${work_dir}.job"
  else
    sed -i 's/job_state = R/job_state = E/g' "${work_dir}.job"
    echo '   ' ftime = $(date) >> "${work_dir}.job"
  fi
fi

###############################################


