# Copyright 2023 Till Blaha (Delft University of Technology)
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU Lesser General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option) any
# later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT ANY
# WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
# PARTICULAR PURPOSE. See the GNU Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License along
# with this program.
#
# If not, see <https://www.gnu.org/licenses/>.


# packages
import yaml
try:
    from yaml import CLoader as Loader, CDumper as Dumper
except ImportError:
    from yaml import Loader, Dumper

from jinja2 import Environment, FileSystemLoader
import os
import re
import keyword
import semver
from argparse import ArgumentParser, ArgumentError

# constants
BASE_DIR = os.path.join(os.path.dirname(__file__), "..")
MSGS_DIR = os.path.join(BASE_DIR, "msgs")
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
# PI_MSG_MAX_ID = 0xFE

# beun: parse ID and PAYLOAD limits from protocol.h.j2
for line in open(os.path.join(TEMPLATES_DIR, "pi-protocol.h.j2")).readlines():
    parts = line.split()
    if len(parts) != 3:
        continue

    if (parts[0] == "#define") and (parts[1] == "PI_MSG_MAX_ID"):
        # should automatically recognize base16 due to 0x
        PI_MSG_MAX_ID = int(parts[2], 0)
    if (parts[0] =="#define" and (parts[1] == "PI_MSG_MAX_PAYLOAD_LEN")):
        PI_MSG_MAX_PAYLOAD_LEN = int(parts[2], 0)

DATATYPE_LENGTHS = {
    'uint8_t': 1,
    'uint16_t': 2,
    'uint32_t': 4,
    'uint64_t': 8,
    'int8_t': 1,
    'int16_t': 2,
    'int32_t': 4,
    'int64_t': 8,
    # 'short': 2, # may work on aarch64 with gcc: https://gcc.gnu.org/onlinedocs/gcc/Half-Precision.html
    'float': 4,
    'double': 8,
}

# python struct format characters (always with '<': little endian, no padding)
DATATYPE_STRUCT = {
    'uint8_t': 'B',
    'uint16_t': 'H',
    'uint32_t': 'I',
    'uint64_t': 'Q',
    'int8_t': 'b',
    'int16_t': 'h',
    'int32_t': 'i',
    'int64_t': 'q',
    'float': 'f',
    'double': 'd',
}

LICENSE = """
/*
 * Permission is hereby granted, free of charge, to any person obtaining a copy of
 * this software and associated documentation files (the "Software"), to deal in
 * the Software without restriction, including without limitation the rights to
 * use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies
 * of the Software, and to permit persons to whom the Software is furnished to do
 * so, subject to the following conditions:
 * 
 * The above copyright notice and this permission notice (including the next
 * paragraph) shall be included in all copies or substantial portions of the
 * Software.
 * 
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */
"""

# same license as python comment block
LICENSE_PY = "\n".join(
    ("# " + line.lstrip(" *")).rstrip()
    for line in LICENSE.strip().splitlines()[1:-1]
)

if __name__ == "__main__":
    # parse arguemnts 
    parser = ArgumentParser()
    parser.add_argument("config", help="Must be a y(a)ml file in the same dir as this script.")
    parser.add_argument("--protocol-h-only", required=False, action="store_true", default=False)
    parser.add_argument("--messages-h-only", required=False, action="store_true", default=False)
    parser.add_argument("--messages-c-only", required=False, action="store_true", default=False)
    parser.add_argument("--python-only", required=False, action="store_true", default=False)
    parser.add_argument("--output-dir", required=False, help="Store generated headers here and not next to this script.")

    args = parser.parse_args()
    configFile = args.config

    outputPath = args.output_dir if args.output_dir is not None else BASE_DIR

    if (args.protocol_h_only+args.messages_h_only+args.messages_c_only+args.python_only) > 1:
        raise ArgumentError("Use none or one of --protocol-h-only or --messages-h-only or --messages-c-only or --python-only, but not more")
    generate_all = not (args.protocol_h_only or args.messages_h_only or args.messages_c_only or args.python_only)

    # for checking duplicate ids
    id_list = [] 

    # jinja2 data structure
    data = {}

    # load msgList
    if configFile not in os.listdir(BASE_DIR):
        raise ValueError(f"{configFile} does not exist in {BASE_DIR}")
    config = yaml.load(open(os.path.join(BASE_DIR, configFile), 'r'), Loader)

    # parse version number string
    config['version'] = {}
    version = semver.Version.parse(config['protocol_version'])
    config['version']['major'] = version.major
    config['version']['minor'] = version.minor
    config['version']['patch'] = version.patch

    # check id range and duplicates
    for _, msg in config['include_messages'].items():
        if msg['id'] in id_list:
            raise ValueError(f"Your {configFile} contains messages with duplicate ids!")
        id_list.append(msg['id'])
        if (msg['id'] < 0x00) or (msg['id'] > PI_MSG_MAX_ID):
            raise ValueError(f"Your {configFile} contains messages with ids outside the range 0x00 and PI_MSG_MAX_ID ({PI_MSG_MAX_ID:#x})!")

    #config['max_id'] = max(id_list)

    # load definition of all required messages and calculate payload length
    msgs = []
    for msgNAME in config['include_messages'].keys():
        print(f"Reading file {msgNAME}.y(a)ml")
        msgCandidates = [x for x in os.listdir(MSGS_DIR) \
                        if re.compile(rf'{msgNAME}.y[a]?ml').match(x)]

        if len(msgCandidates) != 1:
            raise ValueError(f"Your {configFile} requires you to provide exactly one file {msgNAME}.yaml or {msgNAME}.yml in {MSGS_DIR}")

        # load yaml definition
        msgDefinition = yaml.load(
            open(os.path.join(MSGS_DIR, msgCandidates[0]), 'r'),
            Loader)

        # parse name
        msgDefinition['nameSNAKE_CAPS'] = msgNAME
        msgDefinition['nameCamelCase'] = \
            msgNAME.replace("_"," ").title().replace(" ","")

        # calculate payload length in bytes
        msgDefinition['payloadLen'] = 0
        msgDefinition['structFmt'] = ''
        msgDefinition['pyTypes'] = {}
        for field, dtype in msgDefinition['fields'].items():
            msgDefinition['payloadLen'] += DATATYPE_LENGTHS[dtype]
            msgDefinition['structFmt'] += DATATYPE_STRUCT[dtype]
            msgDefinition['pyTypes'][field] = 'float' if dtype in ('float', 'double') else 'int'

        if msgDefinition['payloadLen'] > PI_MSG_MAX_PAYLOAD_LEN:
            raise ValueError(f"Sum of payload bytes of message definition {os.path.join(MSGS_DIR,msgNAME)}.y(a)ml exceed PI_MSG_MAX_PAYLOAD_LEN ({PI_MSG_MAX_PAYLOAD_LEN:#x})")

        # find longest field string (for pretty message printing)
        msgDefinition['maxFieldStringLen'] = \
            max(len(item) for item in msgDefinition['fields'].keys())

        msgs.append(msgDefinition)

    # combine to single data structure and give debug output
    data['config'] = config
    data['msgs'] = msgs
    data['license'] = LICENSE
    data['license_py'] = LICENSE_PY
    print(f"Data structure read: {data}")

    # Setup jinja2
    env = Environment(loader = FileSystemLoader(TEMPLATES_DIR),
                      trim_blocks=True,
                      lstrip_blocks=True,
                      )

    # Generate headers!
    # protocol: fill in global mode and version number
    # messages: generate all message data-types, packing and parsing logic
    protocol_h_template = env.get_template('pi-protocol.h.j2')
    messages_h_template = env.get_template('pi-messages.h.j2')
    messages_c_template = env.get_template('pi-messages.c.j2')
    messages_py_template = env.get_template('pi_messages.py.j2')

    if generate_all or args.protocol_h_only:
        filename = os.path.join(outputPath, "pi-protocol.h")
        with open(filename, 'w') as protocol_header:
            print("Writing out protocol header...")
            protocol_header.write(protocol_h_template.render(data))

    if generate_all or args.messages_h_only:
        filename = os.path.join(outputPath, "pi-messages.h")
        with open(filename, 'w') as messages_header:
            print("Writing out messages header...")
            messages_header.write(messages_h_template.render(data))

    if generate_all or args.messages_c_only:
        filename = os.path.join(outputPath, "pi-messages.c")
        with open(filename, 'w') as messages_source:
            print("Writing out messages source...")
            messages_source.write(messages_c_template.render(data))

    if generate_all or args.python_only:
        for msg in msgs:
            for field in msg['fields']:
                if keyword.iskeyword(field) or field.startswith('_') or field in ('ID', 'NAME', 'MODE', 'PAYLOAD_LEN'):
                    raise ValueError(f"Field name '{field}' of message {msg['nameSNAKE_CAPS']} cannot be used in python")
        filename = os.path.join(outputPath, "pi_messages.py")
        with open(filename, 'w') as messages_py:
            print("Writing out python messages...")
            messages_py.write(messages_py_template.render(data))
