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

"""Per-cluster configuration of the BRaaS-HPC add-on.

This module describes every supported HPC cluster: its login host, job
scheduler, partitions/queues, the remote scripts that are run for each job
task and scheduler-specific submission flags.

ID scheme used throughout the add-on:

* ``ClusterId`` - numeric cluster identifier (1 = Barbora, 2 = Karolina,
  3 = LUMI, 4 = Leonardo, 5 = MareNostrum 5 GPP, 6 = MareNostrum 5 ACC,
  7 = Polaris, 8 = Aurora, 9 = Vista, 10 = Frontera, 11 = IT4I CS,
  12 = Barbora NG, 13 = JUPITER).
* ``ClusterNodeTypeId`` - ``10 * ClusterId + 1`` (CPU) or ``+ 2`` (GPU); some
  clusters use the same node type for both.
* ``CommandTemplateId`` - ``10 * ClusterId + offset`` where offset is
  0/1/2 = CPU job init/render/finish and 3/4/5 = GPU job init/render/finish.

Most functions are also exposed through :class:`RaasConfigFunctions`, an
instance of which is stored on the scene as ``scene.raas_config_functions``
so other modules can call the configuration indirectly.
"""

import re
import bpy

# Cluster identifier -> human readable name.
Cluster_items_dict = {
    "BARBORA": "Barbora",
    "KAROLINA": "Karolina",
    "LUMI": "Lumi",
    "LEONARDO": "Leonardo",
    "MARENOSTRUM5GPP": "MareNostrum 5 GPP",
    "MARENOSTRUM5ACC": "MareNostrum 5 ACC",
    "MARENOSTRUM5DATA": "MareNostrum 5 (Data Transfer)",
    "POLARIS": "Polaris",
    "AURORA": "Aurora",
    "VISTA": "Vista",
    "FRONTERA": "Frontera",
    "CS": "IT4I Complementary Systems",
    "BARBORANG": "Barbora NG",
    "JUPITER": "JUPITER",
}

# Clusters whose SSH login always needs a one-time code (keyboard-interactive
# 2FA after the key or password), with the name of the code shown in the dialog.
Cluster_2fa_prompts = {
    "JUPITER": "JSC TOTP Verification code",
}


def two_factor_prompt(cluster_type):
    """Name of the one-time code of a cluster that requires 2FA, None otherwise."""
    return Cluster_2fa_prompts.get(cluster_type)


def two_factor_prompt_for_server(server):
    """Name of the one-time code required by a login host, None otherwise."""
    for cluster_type in Cluster_2fa_prompts:
        if GetServerFromType(cluster_type) == server:
            return Cluster_2fa_prompts[cluster_type]
    return None


# Clusters whose login password itself is a one-time passcode (ALCF: the
# MobilePASS+ passcode; SSH keys are not accepted). Such a cluster always logs in
# with a password, asks for it at every new connection and never remembers it.
Cluster_one_time_passwords = {
    "POLARIS": "MobilePASS+ passcode",
    "AURORA": "MobilePASS+ passcode",
}


def one_time_password(cluster_type):
    """Name of the one-time login password of a cluster, None otherwise."""
    return Cluster_one_time_passwords.get(cluster_type)


def one_time_password_for_server(server):
    """Name of the one-time login password of a login host, None otherwise."""
    for cluster_type in Cluster_one_time_passwords:
        if GetServerFromType(cluster_type) == server:
            return Cluster_one_time_passwords[cluster_type]
    return None


# EnumProperty items for the cluster selection (identifiers are stored in
# preferences/scenes, do not rename them).
Cluster_items = [
    ("BARBORA", "Barbora", ""),
    ("KAROLINA", "Karolina", ""),
    ("LUMI", "Lumi", ""),
    ("LEONARDO", "Leonardo", ""),
    ("MARENOSTRUM5GPP", "MareNostrum 5 GPP", ""),
    ("MARENOSTRUM5ACC", "MareNostrum 5 ACC", ""),
    ("MARENOSTRUM5DATA", "MareNostrum 5 (Data Transfer)", ""),
    ("POLARIS", "Polaris", ""),
    ("AURORA", "Aurora", ""),
    ("VISTA", "Vista", ""),
    ("FRONTERA", "Frontera", ""),
    ("CS", "IT4I Complementary Systems", ""),
    ("BARBORANG", "Barbora NG", ""),
    ("JUPITER", "JUPITER", ""),
]

# Partition (queue) lists per cluster. The variable names must follow the
# pattern "<ClusterIdentifier.capitalize()>_partitions" because they are looked
# up dynamically by raas_pref.cluster_partition_settings_callback().

## Partitions available on Barbora
Barbora_partitions = [
    ("qcpu", "qcpu", ""),
    ("qgpu", "qgpu", ""),
    ("qcpu_biz", "qcpu_biz", ""),
    ("qgpu_biz", "qgpu_biz", ""),
    ("qcpu_exp", "qcpu_exp", ""),
    ("qgpu_exp", "qgpu_exp", ""),
    ("qcpu_free", "qcpu_free", ""),
    ("qgpu_free", "qgpu_free", ""),
    ("qcpu_long", "qcpu_long", ""),
    ("qcpu_preempt", "qcpu_preempt", ""),
    ("qgpu_preempt", "qgpu_preempt", ""),
    ("qdgx", "qdgx", ""),
    ("qfat", "qfat", ""),
    ("qviz", "qviz", "")
]

## Partitions available on Barbora NG (same as Barbora)
Barborang_partitions = list(Barbora_partitions)

## Partitions available on Karolina
Karolina_partitions = [
    ("qcpu", "qcpu", ""),
    ("qgpu", "qgpu", ""),
    ("qcpu_biz", "qcpu_biz", ""),
    ("qgpu_biz", "qgpu_biz", ""),
    ("qcpu_exp", "qcpu_exp", ""),
    ("qgpu_exp", "qgpu_exp", ""),
    ("qcpu_free", "qcpu_free", ""),
    ("qgpu_free", "qgpu_free", ""),
    ("qcpu_long", "qcpu_long", ""),
    ("qcpu_preempt", "qcpu_preempt", ""),
    ("qgpu_preempt", "qgpu_preempt", ""),
    ("qfat", "qfat", ""),
    ("qviz", "qviz", "")
]

## Partitions available on JUPITER (JSC, GH200 booster nodes; check with sinfo)
Jupiter_partitions = [
    ("booster", "booster", ""),
    ("develbooster", "develbooster", ""),
]

## Partitions available on Lumi (partitions by node only)
Lumi_partitions = [
    ("standard-g", "standard-g (LUMI-G)", ""),  # Lumi-G, whole nodes
    ("small-g", "small-g (LUMI-G, shared nodes)", ""),  # Lumi-G, 1 GPU of a node
    # not dev-g: its QoS allows one submitted job per user, a job here is 3 Slurm jobs
    ("standard", "standard (LUMI-C)", "")  # Lumi-C
]

## LUMI-G partitions with shared nodes: jobs there request their CPUs (-c)
LUMI_SHARED_GPU_PARTITIONS = ('small-g',)

## Partitions available on Leonardo
Leonardo_partitions = [
    ("boost_usr_prod", "boost_usr_prod", ""),
]

## Partitions (QoS) available on MareNostrum 5 GPP
Marenostrum5gpp_partitions = [
    ("gp_bsccase", "gp_bsccase", ""),
    ("gp_bsccs", "gp_bsccs", ""),
    ("gp_bsces", "gp_bsces", ""),
    ("gp_bscls", "gp_bscls", ""),
    ("gp_data", "gp_data", ""),
    ("gp_debug", "gp_debug", ""),
    ("gp_ehpc", "gp_ehpc", ""),
    ("gp_hbm", "gp_hbm", ""),
    ("gp_interactive", "gp_interactive", ""),
    ("gp_resa", "gp_resa", ""),
    ("gp_resb", "gp_resb", ""),
    ("gp_resc", "gp_resc", ""),
    ("gp_training", "gp_training", ""),
]

## Partitions (QoS) available on MareNostrum 5 ACC
Marenostrum5acc_partitions = [
    ("acc_bsccase", "acc_bsccase", ""),
    ("acc_bsccs", "acc_bsccs", ""),
    ("acc_bsces", "acc_bsces", ""),
    ("acc_bscls", "acc_bscls", ""),
    ("acc_debug", "acc_debug", ""),
    ("acc_ehpc", "acc_ehpc", ""),
    ("acc_interactive", "acc_interactive", ""),
    ("acc_resa", "acc_resa", ""),
    ("acc_resb", "acc_resb", ""),
    ("acc_resc", "acc_resc", ""),
    ("acc_training", "acc_training", ""),
]

## MareNostrum 5 data transfer node (no scheduler, no partitions)
Marenostrum5data_partitions = [
]

## Queues available on Polaris (PBS)
Polaris_partitions = [
    ("debug", "debug", ""),
    ("debug-scaling", "debug-scaling", ""),
    ("prod", "prod", ""),
    ("preemptable", "preemptable", ""),
    ("demand", "demand", ""),
]

## Queues available on Aurora (PBS)
Aurora_partitions = [
    ("debug", "debug", ""),
    ("debug-scaling", "debug-scaling", ""),
    ("prod", "prod", ""),
]

## Partitions available on VISTA
Vista_partitions = [
    ("gh", "gh", ""),
    ("gh-dev", "gh-dev", ""),
]

## Partitions available on Frontera
Frontera_partitions = [
    ("small", "small", ""),
    ("development", "development", ""),
    ("flex", "flex", ""),
]

## Partitions available on IT4I Complementary Systems
Cs_partitions = [
    ("p01-arm", "p01-arm", ""),
    ("p02-intel", "p02-intel", ""),
    ("p03-amd", "p03-amd", ""),
    ("p04-edge", "p04-edge", ""),
    ("p05-synt", "p05-synt", ""),
    ("p06-arm", "p06-arm", ""),
    ("p07-power", "p07-power", ""),
    ("p08-amd", "p08-amd", ""),
    ("p10-intel", "p10-intel", ""),
    ("p11-grace", "p11-grace", ""),
    ("p12-turin", "p12-turin", ""),
    ("p13-granite", "p13-granite", ""),
]

# Job types (requested resources).
JobQueue_items = [
    ("JOB_CPU", "CPU", ""),
    ("JOB_GPU", "GPU", ""),
]

JobQueue_items_dict = {
    "JOB_CPU": "CPU",
    "JOB_GPU": "GPU",
}

# Imported after the constants above: raas_jobs/raas_connection import this
# module as well, so keep these imports here to avoid circular-import issues.
from . import raas_jobs
from . import raas_connection

##################################################################
# SSH backends that can be selected per cluster preset.
ssh_library_items = [
    ("PARAMIKO", "Paramiko", ""),
    ("SYSTEM", "System", ""),
    ("ASYNCSSH", "AsyncSSH", ""),
]

# Account types used for uploading a generated SSH key.
account_types_items = [
    ("EDUID", "e-INFRA CZ (eduID.cz)", ""),
    ("IT4I", "IT4I", ""),
]


##################################################################
def GetBlenderClusterVersion():
    """Return the running Blender version string with spaces replaced by '_'."""
    return (str(bpy.app.version_string)).replace(' ', '_')


##################################################################
async def CreateJob(context, token):
    """Create and submit a job for the cluster and job type selected in the scene.

    JobTaskInfo(job_cores, ClusterNodeTypeId, CommandTemplateId) describes one
    task; the trailing arguments are FileTransferMethodId and ClusterId.
    Most clusters run three dependent tasks (init, render, finish); Polaris and
    Aurora run only the render task (CreateJobTask1Dep).
    """
    blender_job_info_new = context.scene.raas_blender_job_info_new
    job_type = blender_job_info_new.job_type

    if blender_job_info_new.cluster_type == 'BARBORA':

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(36, 11, 10), raas_jobs.JobTaskInfo(36, 11, 11), raas_jobs.JobTaskInfo(36, 11, 12), 2, 1)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(24, 12, 13), raas_jobs.JobTaskInfo(24, 12, 14), raas_jobs.JobTaskInfo(24, 12, 15), 2, 1)

    elif blender_job_info_new.cluster_type == 'KAROLINA':

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(128, 21, 20), raas_jobs.JobTaskInfo(128, 21, 21), raas_jobs.JobTaskInfo(128, 21, 22), 2, 2)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(128, 22, 23), raas_jobs.JobTaskInfo(128, 22, 24), raas_jobs.JobTaskInfo(128, 22, 25), 2, 2)

    elif blender_job_info_new.cluster_type == 'LUMI':

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(128, 31, 30), raas_jobs.JobTaskInfo(128, 31, 31), raas_jobs.JobTaskInfo(128, 31, 32), 2, 3)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(128, 32, 33), raas_jobs.JobTaskInfo(128, 32, 34), raas_jobs.JobTaskInfo(128, 32, 35), 2, 3)

    elif blender_job_info_new.cluster_type == 'LEONARDO':

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 41, 40), raas_jobs.JobTaskInfo(32, 41, 41), raas_jobs.JobTaskInfo(32, 41, 42), 2, 4)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 41, 43), raas_jobs.JobTaskInfo(32, 41, 44), raas_jobs.JobTaskInfo(32, 41, 45), 2, 4)

    elif blender_job_info_new.cluster_type == 'MARENOSTRUM5GPP':

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 51, 50), raas_jobs.JobTaskInfo(32, 51, 51), raas_jobs.JobTaskInfo(32, 51, 52), 2, 5)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 51, 53), raas_jobs.JobTaskInfo(32, 51, 54), raas_jobs.JobTaskInfo(32, 51, 55), 2, 5)

    elif blender_job_info_new.cluster_type == 'MARENOSTRUM5ACC':

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 61, 60), raas_jobs.JobTaskInfo(32, 61, 61), raas_jobs.JobTaskInfo(32, 61, 62), 2, 6)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 61, 63), raas_jobs.JobTaskInfo(32, 61, 64), raas_jobs.JobTaskInfo(32, 61, 65), 2, 6)

    elif blender_job_info_new.cluster_type == 'POLARIS':

        # PBS: single render task only (no separate init/finish tasks).
        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask1Dep(context, token, raas_jobs.JobTaskInfo(64, 71, 71), 2, 7)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask1Dep(context, token, raas_jobs.JobTaskInfo(64, 71, 74), 2, 7)

    elif blender_job_info_new.cluster_type == 'AURORA':

        # PBS: single render task only (no separate init/finish tasks).
        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask1Dep(context, token, raas_jobs.JobTaskInfo(32, 81, 81), 2, 8)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask1Dep(context, token, raas_jobs.JobTaskInfo(32, 81, 84), 2, 8)

    elif blender_job_info_new.cluster_type == 'VISTA':

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(72, 91, 90), raas_jobs.JobTaskInfo(72, 91, 91), raas_jobs.JobTaskInfo(72, 91, 92), 2, 9)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(72, 91, 93), raas_jobs.JobTaskInfo(72, 91, 94), raas_jobs.JobTaskInfo(72, 91, 95), 2, 9)

    elif blender_job_info_new.cluster_type == 'FRONTERA':

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 101, 100), raas_jobs.JobTaskInfo(32, 101, 101), raas_jobs.JobTaskInfo(32, 101, 102), 2, 10)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 101, 103), raas_jobs.JobTaskInfo(32, 101, 104), raas_jobs.JobTaskInfo(32, 101, 105), 2, 10)

    elif blender_job_info_new.cluster_type == 'BARBORANG':
        # Barbora NG: same settings as Barbora

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(36, 121, 120), raas_jobs.JobTaskInfo(36, 121, 121), raas_jobs.JobTaskInfo(36, 121, 122), 2, 12)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(24, 122, 123), raas_jobs.JobTaskInfo(24, 122, 124), raas_jobs.JobTaskInfo(24, 122, 125), 2, 12)

    elif blender_job_info_new.cluster_type == 'JUPITER':
        # JUPITER (Slurm)

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 131, 130), raas_jobs.JobTaskInfo(32, 131, 131), raas_jobs.JobTaskInfo(32, 131, 132), 2, 13)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 131, 133), raas_jobs.JobTaskInfo(32, 131, 134), raas_jobs.JobTaskInfo(32, 131, 135), 2, 13)

    elif blender_job_info_new.cluster_type == 'CS':

        if 'JOB_CPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 111, 110), raas_jobs.JobTaskInfo(32, 111, 111), raas_jobs.JobTaskInfo(32, 111, 112), 2, 11)

        elif 'JOB_GPU' in job_type:
            await raas_jobs.CreateJobTask3Dep(context, token, raas_jobs.JobTaskInfo(32, 111, 113), raas_jobs.JobTaskInfo(32, 111, 114), raas_jobs.JobTaskInfo(32, 111, 115), 2, 11)


##################################################################
def GetServer(pid):
    """Return the REST server URL for a project (not used for direct SSH access)."""
    return "" # TODO


##################################################################
def GetServerFromType(cluster_type):
    """Return the SSH login host for a cluster identifier (None if unknown)."""
    if cluster_type == 'BARBORA':
        return 'barbora.it4i.cz'

    elif cluster_type == 'KAROLINA':
        return 'karolina.it4i.cz'

    elif cluster_type == 'LUMI':
        return 'lumi.csc.fi'

    elif cluster_type == 'LEONARDO':
        return 'login.leonardo.cineca.it'

    elif cluster_type == 'MARENOSTRUM5GPP':
        return 'glogin2.bsc.es'

    elif cluster_type == 'MARENOSTRUM5ACC':
        return 'alogin2.bsc.es'

    elif cluster_type == 'MARENOSTRUM5DATA':
        return 'transfer2.bsc.es'

    elif cluster_type == 'POLARIS':
        return 'polaris.alcf.anl.gov'

    elif cluster_type == 'AURORA':
        return 'aurora.alcf.anl.gov'

    elif cluster_type == 'VISTA':
        return 'vista.tacc.utexas.edu'

    elif cluster_type == 'FRONTERA':
        return 'frontera.tacc.utexas.edu'

    elif cluster_type == 'CS':
        return 'login.cs.it4i.cz'

    elif cluster_type == 'BARBORANG':
        return 'barbora2.it4i.cz'

    elif cluster_type == 'JUPITER':
        return 'login.jupiter.fz-juelich.de'


def GetSchedulerFromContext(context):
    """Return the job scheduler ('SLURM', 'PBS' or 'NONE') of the selected cluster."""
    blender_job_info_new = context.scene.raas_blender_job_info_new
    cluster_type = blender_job_info_new.cluster_type

    if cluster_type == 'BARBORA':
        return 'SLURM'

    elif cluster_type == 'KAROLINA':
        return 'SLURM'

    elif cluster_type == 'LUMI':
        return 'SLURM'

    elif cluster_type == 'LEONARDO':
        return 'SLURM'

    elif cluster_type == 'MARENOSTRUM5GPP':
        return 'SLURM'

    elif cluster_type == 'MARENOSTRUM5ACC':
        return 'SLURM'

    elif cluster_type == 'MARENOSTRUM5DATA':
        return 'NONE'

    elif cluster_type == 'POLARIS':
        return 'PBS'

    elif cluster_type == 'AURORA':
        return 'PBS'

    elif cluster_type == 'VISTA':
        return 'SLURM'

    elif cluster_type == 'FRONTERA':
        return 'SLURM'

    elif cluster_type == 'CS':
        return 'SLURM'

    elif cluster_type == 'BARBORANG':
        return 'SLURM'

    elif cluster_type == 'JUPITER':
        return 'SLURM'


def GetDAServer(context):
    """Return the SSH login host of the cluster selected in the scene."""
    blender_job_info_new = context.scene.raas_blender_job_info_new
    return GetServerFromType(blender_job_info_new.cluster_type)


def GetDAClusterPath(context, project_dir, pid):
    """Return the remote directory used for BRaaS-HPC jobs inside the project dir."""
    return project_dir + '/braas-hpc/direct'


def GetDAOpenCallProject(pid):
    """Return the project (account) name passed to the scheduler."""
    return pid


def GetDAQueueMPIProcs(CommandTemplateId):
    """Return (number of GPUs/MPI processes, use MPI) for a GPU render template.

    Only the GPU render templates (10 * ClusterId + 4) have a non-zero value.
    """
    # BARBORA
    if CommandTemplateId == 14:
        return 4, False
    # KAROLINA
    elif CommandTemplateId == 24:
        return 8, False
    # LUMI
    elif CommandTemplateId == 34:
        return 8, False
    # LEONARDO
    elif CommandTemplateId == 44:
        return 4, False
    # "MARENOSTRUM5GPP": "MareNostrum 5 GPP",
    elif CommandTemplateId == 54:
        return 0, False
    # "MARENOSTRUM5ACC": "MareNostrum 5 ACC",
    elif CommandTemplateId == 64:
        return 4, False
    # "POLARIS": "Polaris",
    elif CommandTemplateId == 74:
        return 4, True
    # "AURORA": "Aurora",
    elif CommandTemplateId == 84:
        return 4, False
    # "VISTA": "Vista",
    elif CommandTemplateId == 94:
        return 1, False
    # "FRONTERA": "Frontera",
    elif CommandTemplateId == 104:
        return 4, False
    # "CS": "IT4I Complementary Systems",
    elif CommandTemplateId == 114:
        return 2, False
    # "BARBORANG": "Barbora NG",
    elif CommandTemplateId == 124:
        return 4, False
    # "JUPITER": "JUPITER",
    elif CommandTemplateId == 134:
        return 4, False

    else:
        return 0, False


# ClusterId -> (cores for CPU templates, cores for GPU templates,
#               directory with the cluster scripts in the braas-hpc repository)
_DA_QUEUE_SCRIPT_CLUSTERS = {
    1: (36, 24, 'barbora-slurm'),               # BARBORA
    2: (128, 128, 'karolina-slurm'),            # KAROLINA
    3: (128, 128, 'lumi-slurm'),                # LUMI
    4: (32, 32, 'leonardo-slurm'),              # LEONARDO
    5: (32, 32, 'marenostrum5gpp-slurm'),       # MARENOSTRUM5GPP
    6: (32, 32, 'marenostrum5acc-slurm'),       # MARENOSTRUM5ACC
    7: (64, 64, 'polaris-pbs'),                 # POLARIS
    8: (32, 32, 'aurora-pbs'),                  # AURORA
    9: (72, 72, 'vista-slurm'),                 # VISTA
    10: (32, 32, 'frontera-slurm'),             # FRONTERA
    11: (32, 32, 'cs-slurm'),                   # CS
    12: (36, 24, 'barborang-slurm'),            # BARBORANG
    13: (32, 32, 'jupiter-slurm'),              # JUPITER
}

# CommandTemplateId offset (CommandTemplateId - 10 * ClusterId) ->
# (uses the GPU core count, script file name)
_DA_QUEUE_SCRIPT_TEMPLATES = {
    0: (False, 'job_init.sh'),
    1: (False, 'run_blender_cpu.sh'),
    2: (False, 'job_finish.sh'),
    3: (True, 'job_init.sh'),
    4: (True, 'run_blender_gpu.sh'),
    5: (True, 'job_finish.sh'),
}


def GetDAQueueScript(ClusterId, CommandTemplateId, braas_hpc_remote_path):
    """Return (cores, remote script path) for a cluster and command template.

    Returns (None, None) for an unknown ClusterId. For a known cluster with an
    unknown CommandTemplateId a plain None is returned (kept for compatibility
    with the original implementation).
    """
    cluster = _DA_QUEUE_SCRIPT_CLUSTERS.get(ClusterId)
    if cluster is None:
        return None, None

    cpu_cores, gpu_cores, scripts_dir = cluster
    template = _DA_QUEUE_SCRIPT_TEMPLATES.get(CommandTemplateId - 10 * ClusterId)
    if template is None:
        return None

    use_gpu_cores, script_name = template
    cores = gpu_cores if use_gpu_cores else cpu_cores
    return cores, f'{braas_hpc_remote_path}/scripts/{scripts_dir}/{script_name}'


def GetDAJobSpecialFlags(context, ClusterId, CommandTemplateId, pid_queue):
    """Return extra scheduler (sbatch/qsub) flags for the given cluster and template."""
    custom_flags = ''

    is_karolina = context.scene.raas_blender_job_info_new.cluster_type == 'KAROLINA'

    # GPU render templates (x4) and legacy EEVEE templates (x6, x7) on
    # Barbora, Barbora NG, LUMI, Leonardo and JUPITER request one GPU with --gres.
    if CommandTemplateId in [14, 16, 17, 34, 36, 37, 44, 46, 47, 124, 126, 127, 134, 136, 137]:
        custom_flags = ' --gres=gpu:1'  # fixed number of GPUs

    # Karolina (qgpu*): one GPU requested with --gpus, as documented by IT4I
    # (requesting it also with --gres would ask for the GPU twice).
    if is_karolina and ('gpu' in pid_queue or CommandTemplateId in [24, 26, 27]):
        custom_flags += ' --gpus 1'  # fixed number of GPUs

    if context.scene.raas_blender_job_info_new.cluster_type == 'MARENOSTRUM5ACC':
        custom_flags += ' -c 20 --gres=gpu:1'  # fixed number of GPUs

    if context.scene.raas_blender_job_info_new.cluster_type == 'MARENOSTRUM5ACC' or context.scene.raas_blender_job_info_new.cluster_type == 'MARENOSTRUM5GPP':
        custom_flags += ' -q ' + pid_queue  # fix QoS

    # LUMI-G shared nodes (small-g): a job gets 1 CPU by default (standard-g:
    # the whole node); with its GPU it gets the CPUs of one GCD (7 of 56)
    if ClusterId == 3 and pid_queue in LUMI_SHARED_GPU_PARTITIONS and CommandTemplateId in [34, 36, 37]:
        custom_flags += ' -c 7'

    if ClusterId in [7]: # POLARIS (the working directory is on /grand)
        custom_flags += ' -l filesystems=home:grand:eagle '

    if ClusterId in [8]: # AURORA
        custom_flags += ' -l filesystems=flare '

    if context.scene.raas_blender_job_info_new.cluster_type == 'CS':
        _name, queue, _dir = GetCurrentPidInfo(context, None)
        if queue == 'p02-intel':
            custom_flags += ' -c 64'  # fullnode for p02-intel

    return custom_flags


def _check_install_path(path, name):
    """Safety check of an install directory that is removed with "rm -rf"."""
    if not raas_connection.valid_remote_install_path(path, name):
        raise Exception("Invalid remote path %r: use e.g. ~/%s (the last directory name has to contain '%s')" % (path, name, name))


def GetGitAddonCommand(repository, branch, braas_hpc_remote_path):
    """Return the shell command that (re)clones the scripts repository on the cluster.

    The repository is cloned into a temporary directory first, so a failed
    clone keeps the existing installation.
    """
    _check_install_path(braas_hpc_remote_path, 'braas-hpc')

    path = raas_connection.shell_quote_path(braas_hpc_remote_path)
    tmp = raas_connection.shell_quote_path(braas_hpc_remote_path.rstrip('/') + '.tmp')
    return (
        f'rm -rf {tmp} && '
        f'git clone -q -b {raas_connection.shell_quote(branch)} {raas_connection.shell_quote(repository)} {tmp} && '
        f'rm -rf {path} && mv {tmp} {path}'
    )


def GetBlenderInstallCommand(preset, url_link, blender_remote_path):
    """Return the shell command that downloads and unpacks Blender on the cluster."""
    _check_install_path(blender_remote_path, 'blender')

    # The archive is unpacked into a temporary directory; its single top-level
    # directory (e.g. "blender-5.2.5-linux-x64") becomes blender_remote_path.
    # The old installation is replaced only after a successful download.
    path = raas_connection.shell_quote_path(blender_remote_path)
    tmp = raas_connection.shell_quote_path(blender_remote_path.rstrip('/') + '.tmp')
    url = raas_connection.shell_quote(url_link)
    return (
        f'rm -rf {tmp} && mkdir -p {tmp} && '
        f'wget -q -O {tmp}/blender.tar.xz {url} && '
        f'tar -xf {tmp}/blender.tar.xz -C {tmp} && rm -f {tmp}/blender.tar.xz && '
        f'rm -rf {path} && mv {tmp}/* {path} && rmdir {tmp}'
    )


def GetBlenderPatchCommand(preset, url_link, blender_remote_path):
    """Return a shell command applying cluster-specific patches to the installed Blender.

    No cluster currently needs a patch, so an empty command is returned.
    """
    _check_install_path(blender_remote_path, 'blender')

    cmd = ''
    return cmd


def GetCurrentPidInfo(context, preferences):
    """Return (project/allocation name, partition/queue, remote dir) of the new job."""
    blender_job_info_new = context.scene.raas_blender_job_info_new
    name = blender_job_info_new.job_allocation
    queue = blender_job_info_new.job_partition
    dir = blender_job_info_new.job_remote_dir

    return name, queue, dir


def _jsc_scratch_dir(preset):
    """Ask a JSC cluster for the scratch directory of the preset's project."""
    project = preset.allocation_name.strip()
    if not re.fullmatch(r'[A-Za-z0-9_]+', project):
        raise Exception("Invalid project name %r" % project)
    script = (
        'v=SCRATCH_%(p)s; d="${!v}"; '
        'if [ -z "$d" ] && command -v jutil >/dev/null 2>&1; then '
        'd=$(jutil project dataexport -p %(p)s 2>/dev/null | sed -n "s/^export SCRATCH_[A-Za-z0-9_]*=//p" | head -n 1); '
        'fi; echo "BRAAS_DIR=$d"' % {'p': project})
    server = GetServerFromType(preset.cluster_name.upper())
    res = raas_connection.ssh_command_sync(server, 'bash -lc ' + raas_connection.shell_quote(script), preset) or ''
    for line in reversed(res.splitlines()):
        if line.startswith('BRAAS_DIR='):
            d = line[len('BRAAS_DIR='):].strip().strip('"\'').rstrip('/')
            if d.startswith('/'):
                return d
            break
    raise Exception("The scratch directory of project %s was not found on %s: set Dir in the preset manually"
                    % (project, preset.cluster_name))


def SetPidDir(preset):
    """Fill preset.working_dir with the project/scratch directory of the cluster.

    For some clusters the directory is derived from the allocation name, for
    others it is queried on the cluster over SSH.
    """
    if preset.cluster_name == "LUMI": # ugly but the code needs redesign
        preset.working_dir = "/scratch/" + preset.allocation_name
    elif preset.cluster_name == "LEONARDO": # ugly but the code needs redesign
        preset.working_dir = "/leonardo_scratch/fast/" + preset.allocation_name
    elif preset.cluster_name == "MARENOSTRUM5GPP" or preset.cluster_name == "MARENOSTRUM5ACC" or preset.cluster_name == "MARENOSTRUM5DATA": # ugly but the code needs redesign
        preset.working_dir = "/gpfs/scratch/" + preset.allocation_name.lower() + "/" + preset.raas_da_username
    elif preset.cluster_name == "JUPITER":
        # JSC: the scratch directory of the project ($SCRATCH_<project> in the
        # login environment, or "jutil project dataexport"), one directory per user
        preset.working_dir = _jsc_scratch_dir(preset) + "/" + preset.raas_da_username
    elif preset.cluster_name == "POLARIS": # ugly but the code needs redesign
        preset.working_dir = "/grand/" + preset.allocation_name.lower() + "/" + preset.raas_da_username
    elif preset.cluster_name == "AURORA": # ugly but the code needs redesign
        preset.working_dir = "/lus/flare/projects/" + preset.allocation_name.lower() + "/" + preset.raas_da_username
    elif preset.cluster_name == "VISTA" or preset.cluster_name == "FRONTERA":
        # TACC clusters: use the user's $SCRATCH directory.
        cmd = 'echo $SCRATCH'
        server = GetServerFromType(preset.cluster_name.upper())
        res = raas_connection.ssh_command_sync(server, cmd, preset)
        preset.working_dir = res.strip()
    elif preset.cluster_name in ("BARBORA", "BARBORANG", "KAROLINA", "CS"):  # IT4I clusters only
        cmd = 'it4i-get-project-dir ' + raas_connection.shell_quote(preset.allocation_name.upper())
        server = GetServerFromType(preset.cluster_name.upper())
        res = raas_connection.ssh_command_sync(server, cmd, preset)
        preset.working_dir = res.strip()

    else:
        raise Exception("Unknown cluster name")


class RaasConfigFunctions:
    """Holds references to all configuration functions.

    An instance is stored as ``scene.raas_config_functions`` and other modules
    call the configuration through the ``call_*`` methods, so the functions
    can be replaced at runtime (e.g. by a site-specific configuration).
    """

    def __init__(self):
        # Function pointers
        self.create_job = CreateJob
        self.get_server_from_type = GetServerFromType
        self.get_scheduler_from_context = GetSchedulerFromContext
        self.get_da_server = GetDAServer
        self.get_da_cluster_path = GetDAClusterPath
        self.get_da_open_call_project = GetDAOpenCallProject
        self.get_da_queue_mpi_procs = GetDAQueueMPIProcs
        self.get_da_queue_script = GetDAQueueScript
        self.get_special_job_flags = GetDAJobSpecialFlags
        self.get_git_addon_command = GetGitAddonCommand
        self.get_blender_install_command = GetBlenderInstallCommand
        self.get_blender_patch_command = GetBlenderPatchCommand
        self.get_current_pid_info = GetCurrentPidInfo
        self.set_pid_dir = SetPidDir

    # Convenience methods that can be called on the instance

    async def call_create_job(self, context, token):
        """Creates a job with the given context and token"""
        return await self.create_job(context, token)

    def call_get_server_from_type(self, cluster_type):
        """Gets server from cluster type"""
        return self.get_server_from_type(cluster_type)

    def call_get_scheduler_from_context(self, context):
        """Gets scheduler from context"""
        return self.get_scheduler_from_context(context)

    def call_get_da_server(self, context):
        """Gets DA server from context"""
        return self.get_da_server(context)

    def call_get_da_cluster_path(self, context, project_dir, pid):
        """Gets DA cluster path"""
        return self.get_da_cluster_path(context, project_dir, pid)

    def call_get_da_open_call_project(self, pid):
        """Gets DA open call project"""
        return self.get_da_open_call_project(pid)

    def call_get_da_queue_mpi_procs(self, command_template_id):
        """Gets DA queue MPI processes count"""
        return self.get_da_queue_mpi_procs(command_template_id)

    def call_get_da_queue_script(self, cluster_id, command_template_id, braas_hpc_remote_path):
        """Gets DA queue script"""
        return self.get_da_queue_script(cluster_id, command_template_id, braas_hpc_remote_path)

    def call_get_special_job_flags(self, context, cluster_id, command_template_id, pid_queue):
        """Gets special job flags"""
        return self.get_special_job_flags(context, cluster_id, command_template_id, pid_queue)

    def call_get_git_addon_command(self, repository, branch, braas_hpc_remote_path):
        """Gets git addon command"""
        return self.get_git_addon_command(repository, branch, braas_hpc_remote_path)

    def call_get_blender_install_command(self, preset, url_link, blender_remote_path):
        """Gets Blender install command"""
        return self.get_blender_install_command(preset, url_link, blender_remote_path)

    def call_get_blender_patch_command(self, preset, url_link, blender_remote_path):
        """Gets Blender patch command"""
        return self.get_blender_patch_command(preset, url_link, blender_remote_path)

    def call_get_current_pid_info(self, context, preferences):
        """Gets current PID info"""
        return self.get_current_pid_info(context, preferences)

    def call_set_pid_dir(self, preset):
        """Sets PID directory"""
        return self.set_pid_dir(preset)
