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

"""Helpers for the (legacy) BRaaS REST/HEAppE server API.

Contains JSON helpers (json_dumps, fill_items) used by the job code and the
HTTP POST helpers used for token authentication and job reports. Jobs
themselves are submitted directly over SSH (see raas_connection/raas_jobs).
"""

import logging
import json
import requests
import bpy

log = logging.getLogger(__name__)


def get_endpoint(endpoint_path=None):
    """Return the full URL of a REST endpoint for the currently selected project.

    The base URL comes from raas_config.GetServer().
    """
    from . import raas_pref
    from . import raas_config
    import urllib.parse

    pid_name, pid_queue, pid_dir = bpy.context.scene.raas_config_functions.call_get_current_pid_info(bpy.context, raas_pref.preferences())
    base_url = raas_config.GetServer(pid_name.lower())

    # urljoin() is None-safe for the 2nd parameter.
    return urllib.parse.urljoin(base_url, endpoint_path)


async def post_json(endpoint, data_json):
    """POST a JSON string to an endpoint and return the response text.

    Raises an exception for non-2xx HTTP status codes.
    """
    url = get_endpoint(endpoint)

    print('Sending request to: %s' % url)
    raas_client = requests.session()
    response = raas_client.request('POST', url, data = data_json, headers={'Content-Type': 'application/json'})

    if 200 > response.status_code or 299 < response.status_code:
        raise Exception('Http post error: text: %s, status: %d, url: %s' % (response.text, response.status_code, url))

    return response.text


async def post(endpoint, data):
    """POST a Python object as JSON and return the decoded JSON response."""
    data_json = json_dumps(data)
    resp = await post_json(endpoint, data_json)
    try:
        resp_json = json.loads(resp)
    except json.JSONDecodeError:
        raise Exception('JSONDecodeError: {}'.format(resp))

    return resp_json


async def get_token(username: str, password: str) -> str:
    """Authenticate with username/password and return the session token (UUID)."""
    data = {
        "Credentials" : {
            "Username" : username,
            "Password" : password,
        }
    }

    if username is None or len(username) < 1 or password is None or len(password) < 1:
        raise Exception('username or password is empty')

    data_json = json_dumps(data)
    resp = await post_json("UserAndLimitationManagement/AuthenticateUserPassword", data_json)

    # The token is a quoted UUID: 36 characters + 2 quotes.
    if resp is None or len(resp) != 38:
        raise Exception('username or password is wrong')

    return resp.replace('"','')


# Local property name -> key in the server JSON (used by fill_items()).
local_to_server_map = {
    "Id" : "Id",
    "Name" : "Name",
    "State" : "State",
    "Priority" : "Priority",
    "Project" : "Project",
    "CreationTime" : "CreationTime",
    "SubmitTime" : "SubmitTime",
    "StartTime" : "StartTime",
    "EndTime" : "EndTime",
    "TotalAllocatedTime" : "TotalAllocatedTime",
    "AllParameters" : "AllParameters",
    "Tasks": "Tasks",

    "Credentials": "Credentials",
    "PrivateKey": "PrivateKey",
    "ServerHostname": "ServerHostname",
    "SharedBasepath": "SharedBasepath",
    "UserName":  "Username"
}

def fill_items(dest, src):
    """Copy values from a server JSON dict into a property group.

    Every attribute of dest is set from src (directly or through
    local_to_server_map) or to None when the key is missing.
    """
    for item in dest.__dir__():
        if item in src:
            dest[item] = src[item]
        elif item in local_to_server_map and local_to_server_map[item] in src:
            dest[item] = src[local_to_server_map[item]]
        else:
            dest[item] = None

def json_dumps(data):
    """Serialize data to compact JSON (no extra whitespace)."""
    return json.dumps(data, separators=(',', ':'))
