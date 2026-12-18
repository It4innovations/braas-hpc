@echo off
REM ######################################################################
REM # This program is free software; you can redistribute it and/or modify
REM # it under the terms of the GNU General Public License as published by
REM # the Free Software Foundation; either version 3 of the License, or
REM # (at your option) any later version.
REM #
REM # This program is distributed in the hope that it will be useful, but
REM # WITHOUT ANY WARRANTY; without even the implied warranty of
REM # MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
REM # General Public License for more details.
REM #
REM # You should have received a copy of the GNU General Public License
REM # along with this program. If not, see <http://www.gnu.org/licenses/>.

REM # (c) IT4Innovations, VSB-TUO
REM ######################################################################
REM Manual installation of Blender and the BRaaS-HPC scripts on MareNostrum 5 GPP
REM from a Windows workstation. Use it when the cluster login nodes cannot
REM download files from the internet: the archives are downloaded locally
REM and copied to the cluster with scp.
REM
REM Requirements: OpenSSH client (ssh, scp) and an SSH host alias "MareNostrum5"
REM in %USERPROFILE%\.ssh\config pointing to the MareNostrum 5 GPP login node.
REM
REM The target paths must match "Blender remote path" (default ~/blender) and
REM "Scripts remote path" (default ~/braas-hpc) in the add-on preferences.
REM ######################################################################
setlocal

set SSH_HOST=MareNostrum5
set BLENDER_SERIES=5.2
set BLENDER_VERSION=5.2.5
set BLENDER_NAME=blender-%BLENDER_VERSION%-linux-x64
set BLENDER_URL=https://ftp.nluug.nl/pub/graphics/blender/release/Blender%BLENDER_SERIES%/%BLENDER_NAME%.tar.xz
set BRAAS_BRANCH=main
set BRAAS_URL=https://github.com/It4innovations/braas-hpc/archive/refs/heads/%BRAAS_BRANCH%.tar.gz

REM ######################################################################
REM Blender

if not exist "%BLENDER_NAME%.tar.xz" (
    echo Downloading Blender %BLENDER_VERSION% for Linux...
    powershell -Command "Invoke-WebRequest -Uri '%BLENDER_URL%' -OutFile '%BLENDER_NAME%.tar.xz'" || goto :error
)

echo Transferring Blender archive to %SSH_HOST%...
scp "%BLENDER_NAME%.tar.xz" %SSH_HOST%:~/blender.tar.xz || goto :error

echo Installing Blender on %SSH_HOST%...
ssh %SSH_HOST% "if [ -d ~/blender ] ; then rm -rf ~/blender ; fi ; cd ~/ ; tar -xf blender.tar.xz ; mv %BLENDER_NAME% ~/blender ; rm blender.tar.xz ;" || goto :error

REM ######################################################################
REM BRaaS-HPC scripts

echo Downloading braas-hpc (%BRAAS_BRANCH%)...
powershell -Command "Invoke-WebRequest -Uri '%BRAAS_URL%' -OutFile 'braas-hpc-%BRAAS_BRANCH%.tar.gz'" || goto :error

echo Transferring braas-hpc archive to %SSH_HOST%...
scp "braas-hpc-%BRAAS_BRANCH%.tar.gz" %SSH_HOST%:~/braas-hpc.tar.gz || goto :error

echo Installing braas-hpc on %SSH_HOST%...
ssh %SSH_HOST% "if [ -d ~/braas-hpc ] ; then rm -rf ~/braas-hpc ; fi ; cd ~/ ; tar -xf braas-hpc.tar.gz ; mv braas-hpc-%BRAAS_BRANCH% ~/braas-hpc ; rm braas-hpc.tar.gz ;" || goto :error

REM ######################################################################
echo Installation completed.
endlocal
exit /b 0

:error
echo Installation failed.
endlocal
exit /b 1
