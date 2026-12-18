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

"""Job specification and scheduler command helpers.

This module:

* builds the JSON job specification of a new render job
  (CreateJobTask3Dep / CreateJobTask1Dep) and stores it in
  ``scene.raas_submitted_job_info_ext_new.AllParameters``,
* turns that specification into a shell command that submits the job
  to Slurm (sbatch) or PBS (qsub) and prints the scheduler job IDs
  (CmdCreateJob),
* builds commands that dump the job status (sacct / qstat) into
  ``<job_name>.job`` files in the remote storage (CmdCreateStatJobFile),
* parses those ``.job`` files back into job dictionaries for the UI job list
  (slurm_parse_slurm_job_lines / pbs_parse_pbs_job_lines / update_job_list).

Internal job state codes (see JobStateExt_items):
    1 CONFIGURING, 2 SUBMITTED, 4 QUEUED, 8 RUNNING,
    16 FINISHED, 32 FAILED, 64 CANCELED
"""

import json
import logging
import posixpath
import re
import typing
from pathlib import Path

from . import raas_server
from . import raas_pref
from . import raas_config
from . import raas_connection

log = logging.getLogger(__name__)


def split_frames_into_chunks(start_frame: int, end_frame: int, chunk_size: int) -> typing.List[typing.Tuple[int, int]]:
    """Split a frame range into consecutive (chunk_start, chunk_end) chunks of at most chunk_size frames."""

    chunks = []
    frame = start_frame
    while frame <= end_frame:
        chunk_end = min(frame + chunk_size - 1, end_frame)
        chunks.append((frame, chunk_end))
        frame = chunk_end + 1
    return chunks


def compute_jobs_from_chunk_size(start_frame: int, end_frame: int, chunk_size: int) -> int:
    """Number of jobs/nodes required to render [start_frame, end_frame] using chunks of chunk_size frames."""

    return len(split_frames_into_chunks(start_frame, end_frame, max(1, chunk_size)))


class JobTaskInfo:
    """Resources of one job task: core count, node type and command template (queue script) ID."""

    def __init__(self, job_cores, ClusterNodeTypeId, CommandTemplateId):
        self.job_cores = job_cores
        self.ClusterNodeTypeId = ClusterNodeTypeId
        self.CommandTemplateId = CommandTemplateId


def _store_new_job_spec(context, blender_job_info_new, data):
    """Store the job specification in the "new job" item; CmdCreateJob() reads it from there."""
    item = context.scene.raas_submitted_job_info_ext_new
    item.Id = 0
    item.Name = blender_job_info_new.job_name
    item.State = "CONFIGURING"
    item.Priority = "AVERAGE"
    item.Project = blender_job_info_new.job_project
    item.AllParameters = raas_server.json_dumps(data)


async def CreateJobTask3Dep(context,
                            token,
                            job_task1: JobTaskInfo,
                            job_task2: JobTaskInfo,
                            job_task3: JobTaskInfo,
                            FileTransferMethodId,
                            ClusterId):
    """Build a 3-task job specification: init -> render -> finish.

    task1 prepares the job (job_init), task2 renders the frames (optionally as a
    job array, one array element per frame chunk) and task3 collects the results
    (job_finish). Each task depends on the previous one. The specification is
    stored via _store_new_job_spec().
    """
    blender_job_info_new = context.scene.raas_blender_job_info_new
    job_type = blender_job_info_new.job_type

    pref = raas_pref.preferences()
    preset = pref.cluster_presets[context.scene.raas_cluster_presets_index]

    username = preset.raas_da_username
    use_xorg = str(job_type == 'ORIGEEVEE' or job_type == 'ORIGWORKBENCH')
    gpus1, use_mpi1 = context.scene.raas_config_functions.call_get_da_queue_mpi_procs(job_task1.CommandTemplateId)
    gpus2, use_mpi2 = context.scene.raas_config_functions.call_get_da_queue_mpi_procs(job_task2.CommandTemplateId)
    gpus3, use_mpi3 = context.scene.raas_config_functions.call_get_da_queue_mpi_procs(job_task3.CommandTemplateId)

    if blender_job_info_new.render_type == 'IMAGE':
        job_arrays = None
        frame_start = blender_job_info_new.frame_current
        frame_end = blender_job_info_new.frame_current
        max_jobs = 1
        custom_job_arrays = ''
    else:
        frame_start = blender_job_info_new.frame_start
        frame_end = blender_job_info_new.frame_end
        max_jobs = compute_jobs_from_chunk_size(frame_start, frame_end, blender_job_info_new.chunk_size)
        custom_job_arrays = blender_job_info_new.job_arrays

        if len(custom_job_arrays) == 0:
            # One array element per chunk, never more elements than frames.
            if max_jobs > (frame_end - frame_start + 1):
                max_jobs = (frame_end - frame_start + 1)

            if max_jobs < 1:
                job_arrays = None
                max_jobs = 1
            else:
                job_arrays = '%d-%d' % (1, max_jobs)

        else:
            job_arrays = custom_job_arrays
            if use_mpi2 == True:
                print("Custom job arrays are not supported with MPI. Ignoring custom job arrays.")

        # MPI renders all chunks in a single (multi-node) job instead of a job array.
        if use_mpi2 == True:
            job_arrays = None

    # With MPI the single render job needs the cores of all chunks
    # (computed before the values are converted to strings below).
    job_cores2 = job_task2.job_cores
    if use_mpi2 == True:
        job_cores2 = int(job_cores2) * int(max_jobs)

    # Environment variable values must be strings.
    frame_start = str(frame_start)
    frame_end = str(frame_end)
    max_jobs = str(max_jobs)

    use_mpi1 = str(use_mpi1)
    use_mpi2 = str(use_mpi2)
    use_mpi3 = str(use_mpi3)

    gpus2 = "1" if gpus2 else "0"

    blender_param = raas_connection.convert_path_to_linux(blender_job_info_new.blendfile)
    blender_version = raas_config.GetBlenderClusterVersion()
    blender_remote_path = raas_pref.blender_path_for_preset(preset, pref)

    # job_walltime is entered in minutes, the specification uses seconds.
    job_walltime = blender_job_info_new.job_walltime * 60

    task1 = {
        "Name": blender_job_info_new.job_name,
        "MinCores": job_task1.job_cores,
        "MaxCores": job_task1.job_cores,
        "WalltimeLimit": 1800,
        "StandardOutputFile": 'stdout',
        "StandardErrorFile": 'stderr',
        "ProgressFile": 'stdprog',
        "LogFile": 'stdlog',
        "ClusterNodeTypeId":  job_task1.ClusterNodeTypeId,
        "CommandTemplateId": job_task1.CommandTemplateId,
        "Priority": 4,
        "EnvironmentVariables": [
            {
                "Name": "job_project",
                "Value": blender_job_info_new.job_project
            },
            {
                "Name": "job_email",
                "Value": blender_job_info_new.job_email
            },
            {
                "Name": "frame_start",
                "Value": frame_start
            },
            {
                "Name": "frame_end",
                "Value": frame_end
            },
            {
                "Name": "username",
                "Value": username
            },
            {
                "Name": "blender_version",
                "Value": blender_version
            },
            {
                "Name": "blender_remote_path",
                "Value": blender_remote_path
            },
            {
                "Name": "use_xorg",
                "Value": use_xorg
            },
            {
                "Name": "use_mpi",
                "Value": use_mpi1
            },
            {
                "Name": "allocation_name",
                "Value": blender_job_info_new.job_allocation
            },
            {
                "Name": "max_jobs",
                "Value": max_jobs
            },
            {
                "Name": "job_arrays",
                "Value": custom_job_arrays
            },
        ],
        "TemplateParameterValues": [
            {
                "CommandParameterIdentifier": "inputParam",
                "ParameterValue": blender_param
            }
        ]
    }

    task2 = {
        "Name": blender_job_info_new.job_name,
        "MinCores": job_cores2,
        "MaxCores": job_cores2,
        "WalltimeLimit": job_walltime,
        "StandardOutputFile": 'stdout',
        "StandardErrorFile": 'stderr',
        "ProgressFile": 'stdprog',
        "LogFile": 'stdlog',
        "ClusterNodeTypeId":  job_task2.ClusterNodeTypeId,
        "CommandTemplateId": job_task2.CommandTemplateId,
        "Priority": 4,
        "JobArrays": job_arrays,
        "DependsOn": [
            task1
        ],
        "EnvironmentVariables": [
            {
                "Name": "job_project",
                "Value": blender_job_info_new.job_project
            },
            {
                "Name": "job_email",
                "Value": blender_job_info_new.job_email
            },
            {
                "Name": "frame_start",
                "Value": frame_start
            },
            {
                "Name": "frame_end",
                "Value": frame_end
            },
            {
                "Name": "blender_version",
                "Value": blender_version
            },
            {
                "Name": "blender_remote_path",
                "Value": blender_remote_path
            },
            {
                "Name": "use_xorg",
                "Value": use_xorg
            },
            {
                "Name": "use_mpi",
                "Value": use_mpi2
            },
            {
                "Name": "gpus",
                "Value": gpus2
            },
            {
                "Name": "allocation_name",
                "Value": blender_job_info_new.job_allocation
            },
            {
                "Name": "username",
                "Value": username
            },
            {
                "Name": "max_jobs",
                "Value": max_jobs
            },
            {
                "Name": "job_arrays",
                "Value": custom_job_arrays
            },
        ],
        "TemplateParameterValues": [
            {
                "CommandParameterIdentifier": "inputParam",
                "ParameterValue": blender_param
            }
        ]
    }

    task3 = {
        "Name": blender_job_info_new.job_name,
        "MinCores": job_task3.job_cores,
        "MaxCores": job_task3.job_cores,
        "WalltimeLimit": job_walltime,
        "StandardOutputFile": 'stdout',
        "StandardErrorFile": 'stderr',
        "ProgressFile": 'stdprog',
        "LogFile": 'stdlog',
        "ClusterNodeTypeId":  job_task3.ClusterNodeTypeId,
        "CommandTemplateId": job_task3.CommandTemplateId,
        "Priority": 4,
        "DependsOn": [
            task2
        ],
        "EnvironmentVariables": [
            {
                "Name": "job_project",
                "Value": blender_job_info_new.job_project
            },
            {
                "Name": "job_email",
                "Value": blender_job_info_new.job_email
            },
            {
                "Name": "frame_start",
                "Value": frame_start
            },
            {
                "Name": "frame_end",
                "Value": frame_end
            },
            {
                "Name": "blender_version",
                "Value": blender_version
            },
            {
                "Name": "blender_remote_path",
                "Value": blender_remote_path
            },
            {
                "Name": "use_xorg",
                "Value": use_xorg
            },
            {
                "Name": "use_mpi",
                "Value": use_mpi3
            },
            {
                "Name": "allocation_name",
                "Value": blender_job_info_new.job_allocation
            },
            {
                "Name": "max_jobs",
                "Value": max_jobs
            },
            {
                "Name": "job_arrays",
                "Value": custom_job_arrays
            },
        ],
        "TemplateParameterValues": [
            {
                "CommandParameterIdentifier": "inputParam",
                "ParameterValue": blender_param
            }
        ]
    }

    job = {
        "Name":  blender_job_info_new.job_name,
        "MinCores": job_task1.job_cores,
        "MaxCores": job_task1.job_cores,
        "Priority": 4,
        "Project":  blender_job_info_new.job_project,
        "FileTransferMethodId":  FileTransferMethodId,
        "ClusterId":  ClusterId,
        "EnvironmentVariables":  None,
        "WaitingLimit": 0,
        "WalltimeLimit": job_walltime,
        "Tasks":  [
            task1,
            task2,
            task3
        ]
    }

    data = {
        "JobSpecification": job,
        "SessionCode": token
    }

    _store_new_job_spec(context, blender_job_info_new, data)


async def CreateJobTask1Dep(context,
                            token,
                            job_task2: JobTaskInfo,
                            FileTransferMethodId,
                            ClusterId):
    """Build a single-task job specification containing only the render task.

    Same as the render task (task2) of CreateJobTask3Dep, without the init and
    finish tasks. The specification is stored via _store_new_job_spec().
    """
    blender_job_info_new = context.scene.raas_blender_job_info_new
    job_type = blender_job_info_new.job_type

    pref = raas_pref.preferences()
    preset = pref.cluster_presets[context.scene.raas_cluster_presets_index]

    username = preset.raas_da_username
    use_xorg = str(job_type == 'ORIGEEVEE' or job_type == 'ORIGWORKBENCH')
    gpus2, use_mpi2 = context.scene.raas_config_functions.call_get_da_queue_mpi_procs(job_task2.CommandTemplateId)

    if blender_job_info_new.render_type == 'IMAGE':
        job_arrays = None
        frame_start = blender_job_info_new.frame_current
        frame_end = blender_job_info_new.frame_current
        max_jobs = 1
        custom_job_arrays = ''
    else:
        frame_start = blender_job_info_new.frame_start
        frame_end = blender_job_info_new.frame_end
        max_jobs = compute_jobs_from_chunk_size(frame_start, frame_end, blender_job_info_new.chunk_size)
        custom_job_arrays = blender_job_info_new.job_arrays

        if len(custom_job_arrays) == 0:
            # One array element per chunk, never more elements than frames.
            if max_jobs > (frame_end - frame_start + 1):
                max_jobs = (frame_end - frame_start + 1)

            if max_jobs < 1:
                job_arrays = None
                max_jobs = 1
            else:
                job_arrays = '%d-%d' % (1, max_jobs)
        else:
            job_arrays = custom_job_arrays
            if use_mpi2 == True:
                print("Custom job arrays are not supported with MPI. Ignoring custom job arrays.")

        # MPI renders all chunks in a single (multi-node) job instead of a job array.
        if use_mpi2 == True:
            job_arrays = None

    # With MPI the single job needs the cores of all chunks.
    job_cores2 = job_task2.job_cores
    if use_mpi2 == True:
        job_cores2 = int(job_cores2) * int(max_jobs)

    # Environment variable values must be strings.
    frame_start = str(frame_start)
    frame_end = str(frame_end)
    max_jobs = str(max_jobs)

    use_mpi2 = str(use_mpi2)
    gpus2 = "1" if gpus2 else "0"

    blender_param = raas_connection.convert_path_to_linux(blender_job_info_new.blendfile)
    blender_version = raas_config.GetBlenderClusterVersion()
    blender_remote_path = raas_pref.blender_path_for_preset(preset, pref)

    # job_walltime is entered in minutes, the specification uses seconds.
    job_walltime = blender_job_info_new.job_walltime * 60

    task2 = {
        "Name": blender_job_info_new.job_name,
        "MinCores": job_cores2,
        "MaxCores": job_cores2,
        "WalltimeLimit": job_walltime,
        "StandardOutputFile": 'stdout',
        "StandardErrorFile": 'stderr',
        "ProgressFile": 'stdprog',
        "LogFile": 'stdlog',
        "ClusterNodeTypeId":  job_task2.ClusterNodeTypeId,
        "CommandTemplateId": job_task2.CommandTemplateId,
        "Priority": 4,
        "JobArrays": job_arrays,
        "EnvironmentVariables": [
            {
                "Name": "job_project",
                "Value": blender_job_info_new.job_project
            },
            {
                "Name": "job_email",
                "Value": blender_job_info_new.job_email
            },
            {
                "Name": "frame_start",
                "Value": frame_start
            },
            {
                "Name": "frame_end",
                "Value": frame_end
            },
            {
                "Name": "blender_version",
                "Value": blender_version
            },
            {
                "Name": "blender_remote_path",
                "Value": blender_remote_path
            },
            {
                "Name": "use_xorg",
                "Value": use_xorg
            },
            {
                "Name": "use_mpi",
                "Value": use_mpi2
            },
            {
                "Name": "gpus",
                "Value": gpus2
            },
            {
                "Name": "allocation_name",
                "Value": blender_job_info_new.job_allocation
            },
            {
                "Name": "username",
                "Value": username
            },
            {
                "Name": "max_jobs",
                "Value": max_jobs
            },
            {
                "Name": "job_arrays",
                "Value": custom_job_arrays
            },
        ],
        "TemplateParameterValues": [
            {
                "CommandParameterIdentifier": "inputParam",
                "ParameterValue": blender_param
            }
        ]
    }

    job = {
        "Name":  blender_job_info_new.job_name,
        "MinCores": job_task2.job_cores,
        "MaxCores": job_task2.job_cores,
        "Priority": 4,
        "Project":  blender_job_info_new.job_project,
        "FileTransferMethodId":  FileTransferMethodId,
        "ClusterId":  ClusterId,
        "EnvironmentVariables":  None,
        "WaitingLimit": 0,
        "WalltimeLimit": job_walltime,
        "Tasks":  [
            task2
        ]
    }

    data = {
        "JobSpecification": job,
        "SessionCode": token
    }

    _store_new_job_spec(context, blender_job_info_new, data)


def _scheduler_job_name(job_project):
    """Sanitize the project name for use as the scheduler job name (-N / --job-name)."""
    return re.sub(r'[^A-Za-z0-9_.-]', '_', Path(job_project).name)[:50] or "job"


def _env_value(value):
    """Make a value safe inside the comma separated --export / -v list.

    Commas would split the value into more variables and quotes are
    interpreted by qsub, so they are replaced (the job scripts only test
    whether e.g. job_arrays is empty).
    """
    return str(value).replace(',', ';').replace('"', '_').replace("'", '_')


def _job_env(task, script, work_dir, depends_on_var=None):
    """Return the shell word with the job environment ("name=value,...") for
    sbatch --export / qsub -v.

    All values are quoted; only ``depends_on="$_N"`` (the scheduler output of
    the previous submission) is left for the shell to expand.
    """
    items = ['%s=%s' % (env['Name'], _env_value(env['Value'])) for env in task['EnvironmentVariables']]
    # The scheduler may run a copy of the script (sbatch), so pass the scripts directory explicitly
    items.append('scripts_dir=' + _env_value(posixpath.dirname(script)))
    items.append('work_dir=' + _env_value(work_dir))

    env = raas_connection.shell_quote(','.join(items))
    if depends_on_var is not None:
        env += ',depends_on="$' + depends_on_var + '"'
    return env


# Allowed job array specifications, e.g. "1-10", "1,3,5-7", "0-15:4%2" (Slurm)
_JOB_ARRAY_RE = re.compile(r'[0-9]+([-:][0-9]+)*(,[0-9]+([-:][0-9]+)*)*(%[0-9]+)?')


def _check_job_arrays(job_arrays):
    """Return job_arrays if it is a valid job array specification, raise ValueError otherwise."""
    job_arrays = str(job_arrays).replace(' ', '')
    if not _JOB_ARRAY_RE.fullmatch(job_arrays):
        raise ValueError("Invalid job array specification: %r (use e.g. 1-10 or 1,3,5-7)" % job_arrays)
    return job_arrays


def CmdCreatePBSJob(context):
    """Create a shell command that submits all tasks of the new job to PBS.

    Each task is submitted with qsub; its job ID is stored in the shell variable
    ``$_<task_id>`` and echoed, so the caller can read the IDs from the output.
    A task with DependsOn waits for the previous task (``-W depend=afterany``).

    Returns:
        tuple: (command string, number of tasks)
    """
    item = context.scene.raas_submitted_job_info_ext_new
    data = json.loads(item.AllParameters)

    job = data['JobSpecification']
    job_name = job['Name']
    job_project = _scheduler_job_name(job['Project'])

    tasks = job['Tasks']
    cluster_id = job['ClusterId']

    pref = raas_pref.preferences()
    preset = raas_pref.current_preset(context)  # remote paths of the cluster preset

    cmd = ''
    task_id = 0
    for task in tasks:
        command_template_id = task['CommandTemplateId']
        cores, script = context.scene.raas_config_functions.call_get_da_queue_script(cluster_id, command_template_id, raas_pref.scripts_path_for_preset(preset, pref))
        pid_name, pid_queue, pid_dir = context.scene.raas_config_functions.call_get_current_pid_info(context, raas_pref.preferences())

        file = task['TemplateParameterValues'][0]['ParameterValue']

        nodes = int(task['MaxCores'] / cores)

        work_dir = raas_connection.get_direct_access_remote_storage(
            context) + '/' + job_name

        work_dir_stderr = work_dir + '/' + task['StandardErrorFile']
        work_dir_stdout = work_dir + '/' + task['StandardOutputFile']

        # WalltimeLimit (seconds) -> h:m:s
        mm, ss = divmod(task['WalltimeLimit'], 60)
        hh, mm = divmod(mm, 60)
        walltime = str(hh) + ':' + str(mm) + ':' + str(ss)

        job_array = ''
        if task.get('JobArrays') is not None:
            job_array = ' -J ' + raas_connection.shell_quote(_check_job_arrays(task['JobArrays']))

        depends_on = ''
        depends_on_var = None
        if 'DependsOn' in task:
            depends_on_var = '_' + str(task_id - 1)
            depends_on = ' -W depend=afterany:$' + depends_on_var

        # Environment passed to the job: "name=value,name=value,..."
        job_env = _job_env(task, script, work_dir, depends_on_var)

        custom_flags = context.scene.raas_config_functions.call_get_special_job_flags(context, cluster_id, command_template_id, pid_queue)
        pid = context.scene.raas_config_functions.call_get_da_open_call_project(pid_name)

        # qsub reads the job script from stdin: one line "<queue script> <blend file>".
        job_script = raas_connection.shell_quote_path(script) + ' ' + raas_connection.shell_quote_path(file)

        cmd = cmd + '_' + str(task_id) + '=$(printf "%s\\n" ' + raas_connection.shell_quote(job_script) + ' | qsub' + \
            ' -A ' + raas_connection.shell_quote(pid) + ' -v ' + job_env + \
            ' -l select=' + str(nodes) + \
            ' -N ' + raas_connection.shell_quote(job_project) + ' -l walltime=' + walltime + \
            ' -e ' + raas_connection.shell_quote_path(work_dir_stderr) + \
            ' -o ' + raas_connection.shell_quote_path(work_dir_stdout) + \
            ' -q ' + raas_connection.shell_quote(pid_queue) + job_array + \
            depends_on + custom_flags + ');echo $_' + str(task_id) + ';'

        task_id = task_id + 1

    print(cmd)
    return cmd, len(tasks)


def CmdCreateSLURMJob(context):
    """Create a shell command that submits all tasks of the new job to Slurm.

    Each task is submitted with sbatch; the job ID (last word of sbatch output,
    ``${_<task_id>##* }``) is echoed, so the caller can read the IDs from the
    output. A task with DependsOn waits for the previous task (``afterok``).

    Args:
        context: Blender context.

    Returns:
        tuple: (command string, number of tasks)
    """
    item = context.scene.raas_submitted_job_info_ext_new
    data = json.loads(item.AllParameters)

    job = data['JobSpecification']
    job_name = job['Name']
    job_project = _scheduler_job_name(job['Project'])

    tasks = job['Tasks']
    cluster_id = job['ClusterId']

    pref = raas_pref.preferences()
    preset = raas_pref.current_preset(context)  # remote paths of the cluster preset

    cmd = ''
    task_id = 0
    for task in tasks:
        command_template_id = task['CommandTemplateId']
        cores, script = context.scene.raas_config_functions.call_get_da_queue_script(cluster_id, command_template_id, raas_pref.scripts_path_for_preset(preset, pref))
        pid_name, pid_queue, pid_dir = context.scene.raas_config_functions.call_get_current_pid_info(context, raas_pref.preferences())

        file = task['TemplateParameterValues'][0]['ParameterValue']

        nodes = int(task['MaxCores'] / cores)

        work_dir = raas_connection.get_direct_access_remote_storage(
            context) + '/' + job_name

        work_dir_stderr = work_dir + '/' + task['StandardErrorFile']
        work_dir_stdout = work_dir + '/' + task['StandardOutputFile']

        # WalltimeLimit (seconds) -> h:m:s
        mm, ss = divmod(task['WalltimeLimit'], 60)
        hh, mm = divmod(mm, 60)
        walltime = str(hh) + ':' + str(mm) + ':' + str(ss)

        job_array = ''
        if task.get('JobArrays') is not None:
            job_array = ' --array=' + raas_connection.shell_quote(_check_job_arrays(task['JobArrays']))

        depends_on = ''
        depends_on_var = None
        if 'DependsOn' in task:
            depends_on_var = '_' + str(task_id - 1)
            # the previous output is "Submitted batch job <id>": keep the last word
            depends_on = ' --dependency=afterok:${' + depends_on_var + '##* }'

        # Environment passed to the job: "name=value,name=value,..."
        job_env = _job_env(task, script, work_dir, depends_on_var)

        custom_flags = context.scene.raas_config_functions.call_get_special_job_flags(context, cluster_id, command_template_id, pid_queue)

        # sbatch runs "<script> <blend file>"
        cmd = cmd + '_' + str(task_id) + '=$(sbatch --account ' + \
            raas_connection.shell_quote(raas_config.GetDAOpenCallProject(pid_name)) + ' --export=' + job_env + \
            ' --nodes=' + str(nodes) + ' --job-name ' + raas_connection.shell_quote(job_project) + \
            ' --time=' + walltime + ' --partition=' + raas_connection.shell_quote(pid_queue) + \
            custom_flags + job_array + \
            ' --error=' + raas_connection.shell_quote_path(work_dir_stderr) + \
            ' --output=' + raas_connection.shell_quote_path(work_dir_stdout) + \
            depends_on + ' ' + raas_connection.shell_quote_path(script) + ' ' + raas_connection.shell_quote_path(file) + \
            '); echo ${_' + str(task_id) + '##* };'

        task_id = task_id + 1

    return cmd, len(tasks)


def CmdCreateJob(context):
    """Create the job submission command for the scheduler of the selected cluster."""
    scheduler = context.scene.raas_config_functions.call_get_scheduler_from_context(context)

    if scheduler == 'SLURM':
        return CmdCreateSLURMJob(context)
    elif scheduler == 'PBS':
        return CmdCreatePBSJob(context)
    else:
        raise ValueError("Unknown scheduler type: {}".format(scheduler))


def CmdCreateStatPBSJobFile(context, pbs_jobs):
    """Create a command that writes ``qstat -fx`` of the job to ``<job_name>.job``.

    Args:
        context: Blender context.
        pbs_jobs (str): PBS job IDs separated by '\\n' (output of CmdCreatePBSJob).
            The second ID (the render task) is used when present, else the first.

    Returns:
        str: Command (empty if there is no job ID).
    """
    item = context.scene.raas_submitted_job_info_ext_new
    data = json.loads(item.AllParameters)

    job = data['JobSpecification']
    job_name = job['Name']

    cmd = ''

    pbs_jobs = pbs_jobs.split('\n')
    pbs_job = pbs_jobs[0]

    if len(pbs_jobs) > 1 and len(pbs_jobs[1]) > 0:
        pbs_job = pbs_jobs[1]

    if len(pbs_job) > 0:
        job_log = raas_connection.get_direct_access_remote_storage(
            context) + '/' + job_name + '.job'
        cmd = cmd + 'qstat -fx ' + raas_connection.shell_quote(pbs_job.strip()) + ' > ' + raas_connection.shell_quote_path(job_log) + ';'

    return cmd


def CmdCreateStatSLURMJobFile(context, slurm_jobs):
    """Create a command that writes ``sacct`` output of the job to ``<job_name>.job``.

    Args:
        context: Blender context.
        slurm_jobs (str): Slurm job IDs separated by '\\n', e.g. '2752\\n2753\\n2754\\n'.
            The second ID (the render task, not init/finish) is used when present,
            else the first.

    Returns:
        str: Command.
    """
    item = context.scene.raas_submitted_job_info_ext_new
    data = json.loads(item.AllParameters)

    job = data['JobSpecification']
    job_name = job['Name']

    cmd = ''

    slurm_jobs = slurm_jobs.split('\n')
    slurm_job = slurm_jobs[0]

    if len(slurm_jobs) > 1 and len(slurm_jobs[1]) > 0:
        slurm_job = slurm_jobs[1]

    # Without a job ID, 'sacct -j' would list all jobs of the user.
    if len(slurm_job) > 0:
        job_log = raas_connection.get_direct_access_remote_storage(
            context) + '/' + job_name + '.job'
        # grep -v omits logging of such as slurmID.batch tasks
        cmd = cmd + 'sacct -j ' + raas_connection.shell_quote(slurm_job.strip()) + \
            ' --format=JobID%20,Jobname%50,state,Submit,start,end | grep -v "\\." > ' \
            + raas_connection.shell_quote_path(job_log) + ';'

    return cmd


def CmdCreateStatJobFile(context, slurm_jobs):
    """Create the job status command for the scheduler of the selected cluster."""
    scheduler = context.scene.raas_config_functions.call_get_scheduler_from_context(context)

    if scheduler == 'SLURM':
        return CmdCreateStatSLURMJobFile(context, slurm_jobs)
    elif scheduler == 'PBS':
        return CmdCreateStatPBSJobFile(context, slurm_jobs)
    else:
        raise ValueError("Unknown scheduler type: {}".format(scheduler))


########################################################################################
# Slurm: parsing of the <job_name>.job files
#
# The files are read with `grep --with-filename "" *.job`, so every line is
# prefixed with the file name. The columns after splitting a line are:
#   [0] <job_name>.job:  [1] JobID  [2] JobName  [3] State  [4] Submit  [5] Start  [6] End
# Job array elements have JobIDs like '1234_1', '1234_[2-5]'.
########################################################################################

def slurm_map_slurm_status(slurm_status):
    """Map a Slurm job state to the internal state code.

    See https://docs.it4i.cz/general/slurm-job-submission-and-execution/#quick-overview-of-common-batch-job-options

    Args:
        slurm_status (str): Slurm job state.

    Returns:
        int: Internal state code (see module docstring).
    """
    # sacct truncates long states to the column width, e.g. 'CANCELLED by 123' -> 'CANCELLED+'
    slurm_status = slurm_status.rstrip('+')
    if slurm_status in ('RUNNING', 'COMPLETING', 'SUSPENDED', 'RESIZING', 'STAGE_OUT'):
        status = 8
    elif slurm_status in ('PENDING', 'CONFIGURING', 'REQUEUE_HOLD', 'REQUEUED', 'REQUEUE_FED'):
        status = 4
    elif slurm_status in ('CANCELLED', 'REVOKED'):
        status = 64
    elif slurm_status == 'COMPLETED':
        status = 16
    else:
        status = 32  # Failed

    return status


def slurm_helper_raas_dict_jobs(id, name, project, cluster_name, job_type, state=None):
    """Create a job dictionary for the UI job list.

    Args:
        id (int): Index in the job list.
        name (str): Full job name (directory name).
        project (str): Project name.
        cluster_name (str): Cluster name.
        job_type (str): Job type (currently unused).
        state (int, optional): Internal state code. Defaults to None (not set).

    Returns:
        dict: Job dictionary.
    """
    item = {}
    item['Id'] = id
    item['Name'] = name
    item['Project'] = project
    item['ClusterName'] = cluster_name
    if state is not None:
        item['State'] = state
    return item


def slurm_helper_read_slurm_job_array(lines):
    """Read consecutive job array lines and compute the overall state of the array.

    Args:
        lines (list): Lines starting with the first line of the job array.

    Returns:
        tuple: (internal state code, number of lines read)
    """
    index = 0
    line = lines[index]
    elements = line.split()
    slurm_id = elements[1].split('.')
    job_statuses = []
    out_of_range = False

    while (not out_of_range
           and "JobID" not in elements[1]
           and "----" not in elements[1]
           and len(slurm_id[0].split('_')) == 2
           and len(elements) == 7):
        if len(slurm_id) != 2:  # skip redundant <slurm_id>.batch / <slurm_id>.extern steps
            job_statuses.append(elements[3].rstrip('+'))  # 'CANCELLED+' -> 'CANCELLED'
        index += 1
        try:
            line = lines[index]  # may raise IndexError at the end of the output
            elements = line.split()
            slurm_id = elements[1].split('.')  # may raise IndexError on a blank line
        except IndexError:
            out_of_range = True

    # Any failure wins, then cancel, running, queued; finished only if all completed.
    final_status = 1
    if ('FAILED' in job_statuses
            or 'NODE_FAIL' in job_statuses
            or 'OUT_OF_MEMORY' in job_statuses
            or 'PREEMPTED' in job_statuses
            or 'TIMEOUT' in job_statuses
            or 'SIGNALING' in job_statuses):
        final_status = 32  # Failed
    elif 'CANCELLED' in job_statuses or 'REVOKED' in job_statuses:
        final_status = 64
    elif 'RUNNING' in job_statuses:
        final_status = 8
    elif 'PENDING' in job_statuses or 'REQUEUED' in job_statuses or 'CONFIGURING' in job_statuses:
        final_status = 4
    # converting a list to a set removes all duplicate values - anything greater than 1 is wrong
    elif job_statuses and 'COMPLETED' == job_statuses[0] and len(set(job_statuses)) == 1:
        final_status = 16

    return final_status, index


def slurm_parse_slurm_job_lines(output, cluster_type, job_type):
    """Parse the Slurm ``.job`` files output into job dictionaries.

    Args:
        output: Raw command output (see the format description above).
        cluster_type: Type of cluster.
        job_type: Type of job.

    Returns:
        List of job dictionaries.
    """
    lines = [line for line in output.split('\n') if line.strip()]
    if not lines:
        return []

    jobs_data = []
    jobs_dict = {}
    job_index = 0
    line_idx = 0

    while line_idx < len(lines):
        line = lines[line_idx]
        elements = line.split()

        if len(elements) < 2:
            line_idx += 1
            continue

        try:
            job_name = elements[0].split(".")[0]
            slurm_id_parts = elements[1].split('.')
        except IndexError:
            line_idx += 1
            continue

        # Skip header and separator lines
        if slurm_is_header_or_separator_line(elements):
            line_idx += 1
            continue

        # Process different types of job entries
        job_data, lines_consumed = slurm_process_job_entry(
            lines[line_idx:], job_name, elements, slurm_id_parts,
            cluster_type, job_type, jobs_dict, job_index
        )

        if job_data:
            if job_name not in jobs_dict:
                jobs_dict[job_name] = job_data
                jobs_data.append(job_data)
                job_index += 1
            else:
                # Update existing job data
                jobs_dict[job_name].update(job_data)

        line_idx += lines_consumed

    return jobs_data


def slurm_is_header_or_separator_line(elements):
    """Check if line is a header or separator line."""
    return (len(elements) > 1 and
            ("JobID" in elements[1] or "----" in elements[1]))


def slurm_process_job_entry(lines, job_name, elements, slurm_id_parts, cluster_type, job_type, jobs_dict, job_index):
    """Process a single job entry and return job data and lines consumed.

    Returns:
        Tuple of (job_data_dict, lines_consumed)
    """
    if len(elements) < 7:
        return None, 1

    # Check for job arrays
    if len(slurm_id_parts[0].split('_')) > 1:
        return slurm_process_job_array(lines, job_name, elements, cluster_type, job_type, job_index)

    # Check for regular job entries
    if (len(slurm_id_parts) == 1 and len(elements) == 7 and
            "JobID" not in elements[1] and "----" not in elements[1]):
        return slurm_process_regular_job(job_name, elements, cluster_type, job_type, job_index), 1

    # Check for submitted jobs (lines with only separators)
    if slurm_is_separator_only_line(elements, lines):
        return slurm_process_submitted_job(job_name, elements, cluster_type, job_type, job_index), 1

    return None, 1


def slurm_process_job_array(lines, job_name, elements, cluster_type, job_type, job_index):
    """Process job array entries."""
    final_status, lines_consumed = slurm_helper_read_slurm_job_array(lines)

    project_name = slurm_extract_project_from_job_name(job_name)
    job_data = slurm_helper_raas_dict_jobs(job_index, job_name, project_name, cluster_type, job_type, final_status)

    # Add timing information if available
    if len(elements) >= 7:
        job_data.update({
            'CreationTime': elements[4],
            'SubmitTime': elements[4],
            'StartTime': elements[5],
            'EndTime': elements[6]
        })

    return job_data, lines_consumed


def slurm_extract_project_from_job_name(job_name):
    """Extracts the full project name from a job's directory name.

    Job names have the form '<19-char timestamp>-<project>' where the timestamp
    is 'YYYY-MM-DD-HHMMSSff' (3 dashes). The project portion can't be read back
    from sacct's Jobname column because sbatch --job-name was given a sanitized
    and truncated project name (see _scheduler_job_name), so it has to be
    recovered from job_name instead.
    """
    name_parts = job_name.split('-')
    if len(name_parts) >= 5:
        return '-'.join(name_parts[4:])  # Everything after the timestamp
    return job_name


def slurm_process_regular_job(job_name, elements, cluster_type, job_type, job_index):
    """Process regular job entries."""
    status = slurm_map_slurm_status(elements[3])
    project_name = slurm_extract_project_from_job_name(job_name)

    job_data = slurm_helper_raas_dict_jobs(job_index, job_name, project_name, cluster_type, job_type, status)
    job_data.update({
        'CreationTime': elements[4],
        'SubmitTime': elements[4],
        'StartTime': elements[5],
        'EndTime': elements[6]
    })

    return job_data


def slurm_process_submitted_job(job_name, elements, cluster_type, job_type, job_index):
    """Process submitted job entries (jobs that haven't started yet)."""
    project_name = slurm_extract_project_from_job_name(job_name)

    return slurm_helper_raas_dict_jobs(job_index, job_name, project_name, cluster_type, job_type, 2)  # SUBMITTED


def slurm_is_separator_only_line(elements, lines):
    """Check if current line contains only separators and next line is different job."""
    if len(elements) < 2:
        return False

    # Check if most elements contain separators
    separator_count = sum(1 for e in elements[1:] if "----" in e)
    has_separators = separator_count > len(elements[1:]) // 2

    if not has_separators or len(lines) < 2:
        return False

    # Check if next line is a different job
    next_elements = lines[1].split()
    if len(next_elements) < 1:
        return False

    current_job = elements[0].split('.')[0]
    next_job = next_elements[0].split('.')[0]

    return current_job != next_job


#########################################################################################
# UI job list
#########################################################################################

def update_job_list(context, jobs_data):
    """Update the UI job list with parsed job data."""
    context.scene.raas_list_jobs.clear()

    # Add jobs in reverse order (newest first)
    for job_data in reversed(jobs_data):
        item = context.scene.raas_list_jobs.add()
        raas_server.fill_items(item, job_data)

        # Load blender_job_info from job.info file
        job_name = job_data.get('Name')
        if job_name:
            job_info_path = raas_connection.get_job_local_storage(job_name) / 'job' / 'job.info'
            if job_info_path.exists():
                try:
                    with open(job_info_path, 'r', encoding='utf-8') as f:
                        job_info_dict = json.load(f)

                    item.blender_job_info_json = json.dumps(job_info_dict)

                except Exception as e:
                    print(f"Failed to load job.info for {job_name}: {e}")

    # Ensure index is valid
    max_index = len(context.scene.raas_list_jobs) - 1
    if context.scene.raas_list_jobs_index > max_index:
        context.scene.raas_list_jobs_index = max_index


#########################################################################################
# PBS: parsing of the <job_name>.job files
#
# The files contain `qstat -fx` output and are read with
# `grep --with-filename "" *.job`, e.g.:
#   <job_name>.job:Job Id: 1234.pbs-server
#   <job_name>.job:    Job_Name = project
#   <job_name>.job:    job_state = F
#   <job_name>.job:    ctime = Mon Jan  1 10:00:00 2024
#########################################################################################

def pbs_parse_pbs_job_lines(output, cluster_type, job_type):
    """Parse PBS job output lines into job data structures.

    Args:
        output: Raw command output
        cluster_type: Type of cluster
        job_type: Type of job

    Returns:
        List of job dictionaries
    """
    lines = [line for line in output.split('\n') if line.strip()]
    if not lines:
        return []

    jobs_data = []
    jobs_dict = {}
    job_index = 0

    for line in lines:
        # Split "<job_name>.job:<property line>"
        parts = line.split(':', 1)
        if len(parts) < 2:
            continue

        job_file = parts[0]
        job_name = job_file.replace('.job', '')

        property_line = parts[1].strip()

        # Initialize job if not exists
        if job_name not in jobs_dict:
            jobs_dict[job_name] = pbs_create_pbs_job_dict(job_index, job_name, cluster_type, job_type)
            jobs_data.append(jobs_dict[job_name])
            job_index += 1

        pbs_parse_pbs_property(jobs_dict[job_name], property_line)

    return jobs_data


def pbs_create_pbs_job_dict(job_index, job_name, cluster_type, job_type):
    """Create initial PBS job dictionary."""
    # Extract project name from job name (after the 'YYYY-MM-DD-HHMMSSff' timestamp)
    project_name = slurm_extract_project_from_job_name(job_name)

    return {
        'Id': job_index,
        'Name': job_name,
        'Project': project_name,
        'ClusterName': cluster_type,
        'State': 1,  # Default to CONFIGURING
        'CreationTime': '',
        'SubmitTime': '',
        'StartTime': '',
        'EndTime': ''
    }


def pbs_parse_pbs_property(job_data, property_line):
    """Parse a single PBS property line and update job data."""

    if property_line.startswith('Job Id:'):
        job_data['PBS_JobId'] = property_line.split('Job Id:')[1].strip()

    elif property_line.startswith('Job_Name ='):
        job_data['PBS_JobName'] = property_line.split('Job_Name =')[1].strip()

    elif property_line.startswith('job_state ='):
        state = property_line.split('job_state =')[1].strip()
        job_data['State'] = pbs_map_pbs_status(state)

    elif property_line.startswith('ctime ='):
        # Creation time; PBS uses ctime also as the submit time
        ctime = property_line.split('ctime =')[1].strip()
        job_data['CreationTime'] = ctime
        job_data['SubmitTime'] = ctime

    elif property_line.startswith('qtime ='):
        # Queue time (when job was queued)
        job_data['StartTime'] = property_line.split('qtime =')[1].strip()

    elif property_line.startswith('mtime ='):
        # Modification time; used as the end time of finished jobs
        # (relies on job_state preceding mtime in the qstat -f output)
        mtime = property_line.split('mtime =')[1].strip()
        if job_data['State'] == 16:  # FINISHED
            job_data['EndTime'] = mtime

    elif property_line.startswith('queue ='):
        job_data['PBS_Queue'] = property_line.split('queue =')[1].strip()

    elif property_line.startswith('Account_Name ='):
        job_data['PBS_Account'] = property_line.split('Account_Name =')[1].strip()

    elif property_line.startswith('resources_used.walltime ='):
        job_data['PBS_WalltimeUsed'] = property_line.split('resources_used.walltime =')[1].strip()

    elif property_line.startswith('resources_used.ncpus ='):
        job_data['PBS_NCpusUsed'] = property_line.split('resources_used.ncpus =')[1].strip()


def pbs_map_pbs_status(pbs_status):
    """Map PBS job states to internal status codes.

    PBS job states:
    - Q: Queued
    - R: Running
    - H: Held
    - E: Exiting
    - F: Finished
    - C: Completed
    - S: Suspended
    - T: Transiting
    - W: Waiting
    - X: Subjob finished/expired (mapped to CANCELED)

    Args:
        pbs_status: PBS status code

    Returns:
        Internal status code (see module docstring), CONFIGURING if unknown.
    """
    status_map = {
        'Q': 4,   # QUEUED
        'H': 4,   # QUEUED (held)
        'W': 4,   # QUEUED (waiting)
        'R': 8,   # RUNNING
        'S': 8,   # RUNNING (suspended, but still allocated)
        'T': 8,   # RUNNING (transiting)
        'E': 8,   # RUNNING (exiting)
        'C': 16,  # FINISHED (completed)
        'F': 16,  # FINISHED
        'X': 64,  # CANCELED
    }

    return status_map.get(pbs_status.upper(), 1)  # Default to CONFIGURING
