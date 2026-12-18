# BRaaS-HPC (Bheappe Add-on v. 2.0) - Blender Rendering-as-a-Service for HPC

#### BLENDER ADD-ON TO EXTEND ITS CAPABILITIES IN TERMS OF RENDERING ON AN HPC CLUSTER

We provide a Python add-on for Blender that can re-formulate a typical user scene rendering task into a specific HPC computational job, which currently works only as an SSH remote client. This add-on has been developed at [IT4Innovations National Supercomputing Center](https://www.it4i.cz/).

## Key Features
- **Multiple HPC Cluster Support**: Connect to various supercomputing facilities including:
    - Support of Slurm-based HPC clusters:
        - Support of [Barbora](https://www.it4i.cz/en/infrastructure/barbora) supercomputer
        - Support of [Barbora NG](https://www.it4i.cz/en/infrastructure/barbora-ng) supercomputer
        - Support of [Karolina](https://www.it4i.cz/en/infrastructure/karolina) supercomputer
        - Support of [LUMI](https://lumi-supercomputer.eu) supercomputer
        - Support of [Leonardo](https://www.hpc.cineca.it/systems/hardware/leonardo) supercomputer
        - Support of [JUPITER](https://www.fz-juelich.de/en/jsc/jupiter) supercomputer
        - Support of [MareNostrum 5](https://www.bsc.es/marenostrum/marenostrum-5) supercomputer
        - Support of [Vista](https://tacc.utexas.edu/systems/vista) supercomputer
        - Support of [Frontera](https://tacc.utexas.edu/systems/frontera) supercomputer

    - Support of PBS-based HPC clusters:
        - Support of [Polaris](https://www.alcf.anl.gov/polaris) supercomputer
        - Support of [Aurora](https://www.alcf.anl.gov/aurora) supercomputer

- **Flexible Authentication**: Support for multiple SSH connection methods:
  - Paramiko (Python SSH library)
  - AsyncSSH (Asynchronous SSH)
  - System (SSH installed in the user system)
  - One-time codes (2FA) at login with Paramiko and AsyncSSH, see [Two-Factor Authentication and One-Time Passcodes](#two-factor-authentication-and-one-time-passcodes)

- **Job Management**: 
  - Submit single image or animation rendering jobs
  - Monitor job status in real-time
  - Cancel running jobs
  - Download rendered outputs and log files
  - View detailed job information and progress

- **Resource Configuration**:
  - Configure multiple cluster presets (allocation, partition, queue)
  - Specify walltime, CPU/GPU resources
  - Support for job arrays for parallel frame rendering
  - Customizable working directories per cluster

- **File Handling**:
  - Automatic packing of Blender files with dependencies
  - Support for external file structures
  - Secure file transfer via SSH/SCP

## Requirements

### System Requirements
- **Blender**: Version 5.2 or higher (tested with Blender 5.2 and 5.3)
- **Python**: 3.13 (bundled with Blender)
- **Operating System**: Windows, Linux, or macOS

### HPC Access Requirements
- Active account on one or more supported HPC clusters
- SSH access credentials (username + private key with passphrase)
- Allocated project/allocation ID on the target cluster
- Network connectivity to the HPC facility

### Python Dependencies
The addon requires the following Python packages (can be installed via the addon preferences):
- `paramiko` - SSH protocol implementation
- `scp` - Secure file copy functionality
- `asyncssh` - Asynchronous SSH client/server
- `blender_asset_tracer` - Packing of .blend files with dependencies and reading frame ranges from .blend files

## Installation

### Step 1: Download the Addon

Download the add-on in zip format: https://github.com/It4innovations/braas-hpc/releases

### Step 2: Install in Blender

1. Open Blender (version 5.2 or higher)

2. Go to **Edit → Preferences** (or **Blender → Preferences** on macOS)

3. Select the **Add-ons** tab

4. Open the drop-down menu (**˅**) in the top-right corner and choose **Install from Disk...**

5. Navigate to the `braas_hpc.zip` file and install it

6. Enable the addon by checking the checkbox next to **System: BRaaS-HPC**

### Step 3: Install Python Dependencies

1. In Blender Preferences, expand the **BRaaS-HPC** addon settings

2. Scroll to the **Dependencies** section

3. Click **Install Dependencies** button

4. Wait for the installation to complete (this may take a few minutes)

5. Restart Blender after installation

### Step 4: Configure HPC Access

BRaaS-HPC add-on properties can be set in ***Blender Preferences*** menu, see figure below.
    
![](img/preferences.png)


#### Add Cluster Preset

1. In the addon preferences, scroll to the **Cluster Presets** section

2. Click the **+** button to add a new cluster preset

3. Configure the preset with:
   - **Cluster Name**: Select your target HPC cluster
   - **Allocation Name**: Your project/allocation ID
   - **Partition Name**: Queue/partition to use
   - **Job Type**: CPU or GPU rendering
   - **Username**: Your HPC username
   - **SSH Library**: Choose authentication method (AsyncSSH recommended)
   - **Private Key Path**: Path to your SSH private key file
   - **Private Key Password**: Passphrase for your private key (or **Password** when **Use Password** is checked)
   - **Use 2FA**: ask for a one-time code at each new connection (always on for JUPITER, Polaris and Aurora, see [Two-Factor Authentication and One-Time Passcodes](#two-factor-authentication-and-one-time-passcodes))
   - **Blender Link (optional)**: download link of the Blender build for this cluster; empty uses the common **Link (Blender)**. Needed for clusters with another CPU architecture, e.g. JUPITER (Linux ARM64 build)
   - **Scripts Remote Path (optional)** and **Blender Remote Path (optional)**: install paths for this cluster; empty uses the common **Scripts remote path** and **Blender remote path** (see [Install Scripts on Clusters](#install-scripts-on-clusters)). Use them when the clusters need different paths, e.g. a project directory instead of the home directory

   Passwords and key passphrases are kept in memory only until Blender is closed; they are never saved in the Blender preferences (`userpref.blend`). Leave them empty to be asked in a dialog at the first connection. Passwords saved by older versions of the add-on are removed from the preferences automatically.

4. Enable the preset by checking the **Is Enabled** checkbox (after **Find Working Directories**)

#### Configure Job Storage

1. Set **Job Storage Path**: Local directory where job files will be stored
   - Example: `C:\Users\YourName\BRaaS_Jobs` (Windows)
   - Example: `/home/yourname/braas_jobs` (Linux)

2. The addon will create subdirectories for each job submission

#### Find Working Directories

1. Click the **Find Working Dirs** button to automatically discover your project directories on configured clusters

2. This fills the **Dir** field of each cluster preset that has a **Project** and an empty **Dir**. A **Dir** that is already set is kept; clear it to find it again. You can also enter **Dir** by hand.

3. On some clusters (e.g. JUPITER, Vista, Frontera and the IT4I clusters) the directory is read on the cluster, so the button logs in to the cluster. A preset that fails does not stop the others; the message lists the found and failed clusters.

#### Install Scripts on Clusters

1. Configure the **Git Repository (Scripts)** field with the rendering scripts repository:
   - Default: `https://github.com/It4innovations/braas-hpc.git`
   - Branch: `main`

2. Set **Scripts remote path**: directory on the cluster where the scripts repository is cloned
   - Default: `~/braas-hpc` (a plain `~/...` or absolute path whose last directory name contains `braas-hpc`, e.g. `~/apps/braas-hpc` or `/path/to/my-braas-hpc`; the directory is replaced on (re)installation)
   - A cluster preset can set its own **Scripts Remote Path (optional)**

3. Set the **Link (Blender)** to the Blender version to use on the cluster:
   - Default: `https://ftp.nluug.nl/pub/graphics/blender/release/Blender5.2/blender-5.2.5-linux-x64.tar.xz`
   - Use the same Blender version on the cluster as on your workstation.
   - A cluster preset can override it with its own **Blender Link (optional)**, e.g. a Linux ARM64 build of the same Blender version for JUPITER.

4. Set **Blender remote path**: directory on the cluster where Blender is installed
   - Default: `~/blender` (a plain `~/...` or absolute path whose last directory name contains `blender`, e.g. `~/apps/blender-5.2` or `/path/to/my-blender`; the directory is replaced on (re)installation)
   - A cluster preset can set its own **Blender Remote Path (optional)**

5. Click **Install scripts and Blender on the cluster(s)** button. The scripts and Blender are installed on every cluster that has an enabled preset (presets that differ only in project or partition share one installation; presets with their own install paths, user or Blender link are installed separately). The new version is downloaded into a temporary directory first, so a failed download keeps the existing installation.

6. After a successful installation on all clusters, **Scripts already installed** and **Blender already installed** are checked automatically. If you installed the scripts or Blender manually, check these boxes yourself. When both are checked, the button changes to **Update scripts and Blender on the cluster(s)**, which reinstalls both on all enabled clusters.

#### Manual Installation (clusters without internet access on login nodes)

For clusters whose login nodes cannot download files (e.g. MareNostrum 5), the folders `scripts/<cluster>-slurm/` contain `install_from_win32.cmd`. The script downloads Blender and the BRaaS-HPC scripts on a Windows workstation and copies them to the cluster with `scp`. It requires an SSH host alias for the cluster in `%USERPROFILE%\.ssh\config`; the Blender version and the host alias are set at the top of the script.

#### Test Connection

1. Click the **Test Connections** button to verify connectivity to all enabled cluster presets

2. Check the Blender Info Editor or System Console for connection results

#### Server Host Keys

The add-on verifies the SSH host key of each cluster (trust on first use):

- **Paramiko / AsyncSSH**: the host key is accepted at the first connection and stored in `known_hosts` in the add-on configuration directory (`<Blender user config>/braas_hpc/known_hosts`); keys from `~/.ssh/known_hosts` are trusted as well. If the server later presents a different key, the connection is refused. When the cluster administrators announce a new host key, remove the old line for the server from that file.
- **System**: `ssh`/`scp` run with `StrictHostKeyChecking=accept-new`, i.e. new hosts are added to `~/.ssh/known_hosts` and changed keys are refused.

#### Two-Factor Authentication and One-Time Passcodes

Some clusters ask for a one-time code at every login. The add-on asks for it in the password dialog when it opens a new connection, and keeps the connection open, so the code is needed only once per connection:

| Cluster | Login | Password dialog |
|---|---|---|
| JUPITER | SSH key + **JSC TOTP Verification code** | Key passphrase (if any) and the verification code |
| Polaris, Aurora (ALCF) | **MobilePASS+ passcode** as the password (SSH keys are not accepted) | Only the passcode; it is never remembered, a new one is needed at the next login |
| Other clusters with **Use 2FA** | Key or password + one-time code | Password / passphrase and the 2FA code |

- For these clusters **Use 2FA** is on automatically. For Polaris and Aurora, **Use Password** is on automatically and a password stored in the preset is ignored.
- Use the SSH Library **Paramiko** or **AsyncSSH**. Both answer the server prompts: password prompts get the password, other prompts (verification code, token) get the code.
- The **System** ssh runs without a terminal and cannot ask for a code. With 2FA it runs in batch mode and stops at once with a hint (instead of waiting). On Linux and macOS it can work over a shared connection that you open yourself in a terminal beforehand (OpenSSH `ControlMaster`/`ControlPersist` in `~/.ssh/config`); Windows OpenSSH does not support it.
- A wrong or already used code is reported as an authentication error; repeat the action and enter a new code.

#### Cluster Notes

- **JUPITER** (Jülich Supercomputing Centre): the compute nodes are ARM (aarch64). Set the preset's **Blender Link (optional)** to a Linux ARM64 build of the same Blender version (the preferences show an error while it is empty). The job scripts are in `scripts/jupiter-slurm`, the partitions are `booster` and `develbooster`, and **Find Working Dirs** sets the working directory to `<scratch directory of the project>/<user>` (read on JUPITER from `$SCRATCH_<project>` or `jutil`). Check the modules and partitions with `ml avail` and `sinfo` on JUPITER before production use.
- **Barbora NG**: job scripts in `scripts/barborang-slurm`; the partitions are those of Barbora.
- **Polaris, Aurora**: PBS clusters, login with the MobilePASS+ passcode (see above).
- The add-on installs the scripts on the cluster with `git clone` of **Git Repository (Scripts)**; new cluster scripts are available there only after they are pushed to that repository (branch).


## Usage

Once configured, you can submit rendering jobs directly from Blender's Render Properties panel. Add-on supports *Cycles* rendering only. Thus it is available only in case *Cycles* is selected as *Render Engine*.

***BRaaS-HPC*** menu is divided in ***Status***, ***New Job*** and ***Jobs*** menus.
See figure below. 

![](img/addon-1.png)

***Status*** menu provides user with information about progress of ongoing action, e.g., sending query for job update etc.

***New Job*** menu enables to define details about a rendering job and submit this job to the selected remote cluster. The particular cluster, allocation and HW partition is selected in the correspoding table. Users can set a project name, specify their email to receive notifications when job is done (only in case you have been assigned computational resources and this email address was used), specify execution parameters (see below) and choose whether to render only a single image or sequence of images (animation).

***Jobs*** menu provides an overview about the submitted jobs showing their actual states and target remote machines. If some particular job from the list in the ***Jobs*** menu is selected, users can download the results to their local folder and browse them by opening a file explorer via a corresponding button. Final and partial results may be downloaded if exist. Jobs in the list that are not finalized can be cancelled on demand by selection the row with the particular job and pressing "Cancel" button. Pressing "Refresh" button refreshes the statuses of jobs. Pressing this button is required from time to time because this action is not provided automatically. Sometimes users are encouraged to perform the refresh action, e.g., after submitting a new job because it may take a while until a new job is initiated on the remote site and can be monitored.

![](img/addon-2.png)

### Accessing the BRaaS-HPC Panel

1. Open a Blender project with a scene ready to render

2. Go to the **Render Properties** tab (camera icon in Properties panel)

3. Scroll down to find the **BRaaS-HPC** section

4. Expand the **New Job** sub-panel

### Submitting a Rendering Job

#### Step 1: Select Cluster Configuration

1. In the **New Job** panel, you'll see a table of available cluster presets

2. Select the cluster preset you want to use by clicking on it

3. The table shows:
   - **Allocation**: Your project ID
   - **Cluster**: The HPC facility name
   - **Partition**: Queue/partition
   - **Type**: CPU or GPU

#### Step 2: Configure Job Parameters

1. **Project Name**: Name of the job (max 50 characters)
   - With **Auto** enabled (default), the name is derived from the name of the rendered .blend file
   - Characters that are not valid in file names are replaced by `_`

2. **Job Email**: (Optional) Email address for job notifications

3. **Render Type**: Choose between:
   - **Image**: Render a single frame
   - **Animation**: Render a frame range

4. **File Type**: Select how to package your Blender file:
   - **Packed .blend file**: The currently open scene is saved and packed with all textures and dependencies (recommended)
   - **Sources in directory**: Select a directory with a .blend file and its external dependencies; the whole directory is uploaded
   - **Source in .blend file**: Select a single .blend file that is uploaded as it is (e.g. a file whose dependencies are already available on the cluster)

5. **Walltime [minutes]**: Maximum time for the job to run (1-2880 minutes)
   - Set this based on your scene complexity
   - Jobs exceeding walltime will be terminated

#### Step 3: Configure Frame Settings

**For Single Image Rendering:**
- The current frame (`frame_current`) will be rendered

**For Animation Rendering:**
- **Frame Auto Detect**: (Enabled by default) Takes the frame range from the scene that is rendered: from the open scene for *Packed .blend file*, or from the selected .blend file for the other file types. Disable it to enter the range manually.
- **Frame Start**: First frame to render
- **Frame End**: Last frame to render
- **Chunk Size**: Number of frames rendered by one job/node (1-10000). The number of jobs/nodes (**Jobs/Nodes**) is computed from the frame range and the chunk size.
- **Job Arrays**: (Optional) Custom frame array specification
  - Example: `1-100:10` renders frames 1, 11, 21, ..., 91
  - Leave empty for automatic frame distribution

#### Step 4: Submit the Job

1. Review all settings carefully

2. Click the **Submit Job** button (with animation icon)

3. The addon will:
   - Pack your Blender file (if needed)
   - Upload files to the HPC cluster
   - Submit the job to the queue
   - Return a Job ID for tracking

4. Monitor the status bar at the top of the panel:
   - **Status**: Shows current operation (IDLE, UPLOADING, RUNNING, etc.)
   - **Progress bar**: Displays operation progress

### Monitoring Jobs

#### View Job List

1. Expand the **Jobs** sub-panel in BRaaS-HPC section

2. Click **List Jobs** to retrieve all your submitted jobs

3. The jobs list displays:
   - **ID**: Unique job identifier
   - **Project**: Job name
   - **Cluster**: Target HPC facility
   - **State**: Job status (CONFIGURING, QUEUED, RUNNING, FINISHED, FAILED, CANCELED)

#### Check Job Details

1. Select a job from the list by clicking on it

2. Click **Show Info** to view detailed job information:
   - Submission time
   - Start time
   - End time
   - Allocated resources
   - All job parameters

#### Download Results

1. Select a finished job from the list

2. Click **Download Files** to retrieve:
   - Rendered output images (in `/out` folder)
   - Log files (in `/log` folder)
   - Job information files (in `/job` folder)

3. Files will be downloaded to your local Job Storage Path in a timestamped subfolder

#### Cancel a Job

1. Select a running or queued job

2. Click **Cancel Job** to terminate the job on the cluster

3. The job state will change to CANCELED

### Managing Jobs

- **Refresh Status**: Click **List Jobs** again to update job states. On Slurm clusters, the states of jobs that are not finished yet (queued, running, completing, ...) are read again from the scheduler (`sacct`), so cancelled, failed or killed jobs no longer stay shown as QUEUED or RUNNING.
- **Filter Jobs**: Use the search box above the job list to filter by name
- **Abort Operation**: If an operation is stuck, click the **Cancel** button (X icon) next to the progress bar

### Notes

- The render scripts on the cluster always run the Blender compositor on the CPU (`scene.render.compositor_device = 'CPU'`). Blender 5.2+ crashes on cluster nodes when the GPU compositor is used in background mode.
- CPU jobs force Cycles to render on the CPU; GPU jobs enable only the GPU devices of the cluster (CUDA, HIP or oneAPI/SYCL).
- LUMI GPU jobs load `LUMI/25.03`, `partition/G`, `rocm/6.3.4`, `PrgEnv-gnu/8.6.0` and `craype-accel-amd-gfx90a`.
- All values passed to the remote shell (paths, project names, e-mail, job arrays) are quoted. Custom job arrays accept only the scheduler syntax, e.g. `1-10`, `1,3,5-7` or `0-15:4`.


# Usage & User Projects
- **Chora** by Gaia Radić: [Aksioma](https://aksioma.org/chora), [GaiaRadic](https://www.gaiaradic.com/chora)
- **Dejvický kampus** by Michal Faltýnek: [Akademik](https://www.vsb.cz/magazin/cs/detail-novinky/?reportId=49300)
- **Holograms**: [Youtube](https://www.youtube.com/watch?v=PKPoO_0nNYA)
- **InfraLab Portfolio**: [IT4I](https://www.it4i.cz/en/infrastructure/visualization-and-virtual-reality-labs/examples-of-our-visualizations)
- **InnovAIte Slovakia: Illuminating Pathways for AI‑Driven Breakthroughs**: [InnovAIte](https://innovaite.sk/)
- **Massively parallel implementation of algorithms for computer graphics**: PhD Thesis by Milan Jaroš
- **Railway simulator for obsacle detection project**: [IT4I News 1](https://www.it4i.cz/en/about/infoservice/news/railway-simulator-for-obsacle-detection-project), [IT4I News 2](https://www.it4i.cz/en/about/infoservice/news/simulator-of-railway-track-conditions-can-help-enhance-railway-safety), [GitLab](https://code.it4i.cz/tacr/simulator)
- **Research Excellence For REgion Sustainability and High-tech Industries**: [REFRESH](https://www.smaragdova.cz/refresh/)
- **Scalable Parallel Astrophysical Codes for Exascale**: [SPACE CoE](https://www.space-coe.eu)
- **Spring**: [Youtube](https://www.youtube.com/watch?v=WhWc3b3KhnY&t=1s)
- **Synthetic SEM image generator**: [GitLab](https://code.it4i.cz/SEM-Image/segment_sem_images_hctpm)
- **Workflow for high-quality visualisation of large-scale CFD simulations by volume rendering**: [Paper](https://doi.org/10.1016/j.advengsoft.2024.103822), [Zenodo](https://zenodo.org/records/13639352)
- **ELI Beamlines**: [9th Users’ Conference of IT4Innovations](https://events.it4i.cz/event/346/attachments/820/2889/01_Valenta_Petr_Machine-learning%20optimization%20of%20laser-driven%20electron%20accelerators.pdf)
- ...


# License
This software is licensed under the terms of the [GNU General Public License v3.0 or later](https://github.com/It4innovations/braas-hpc/blob/main/LICENSE) (GPL-3.0-or-later). `addons/braas_hpc/async_loop.py` is derived from the Blender Cloud add-on (© Blender Foundation) and is licensed under GPL-2.0-or-later.


# Acknowledgement
This work was supported by the Ministry of Education, Youth and Sports of the Czech Republic through the e-INFRA CZ (ID:90254).

This work was supported by the SPACE project. This project has received funding from the European High- Performance Computing Joint Undertaking (JU) under grant agreement No 101093441. This project has received funding from the Ministry of Education, Youth and Sports of the Czech Republic (ID: MC2304).


# Development
AI agent harnesses were used for selected development, testing, and optimization tasks.
