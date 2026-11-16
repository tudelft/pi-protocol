/*
 * Copyright 2024 Till Blaha (Delft University of Technology)
 *
 * This program is free software: you can redistribute it and/or modify it under
 * the terms of the GNU Lesser General Public License as published by the Free
 * Software Foundation, either version 3 of the License, or (at your option) any
 * later version.
 *
 * This program is distributed in the hope that it will be useful, but WITHOUT ANY
 * WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
 * PARTICULAR PURPOSE. See the GNU Lesser General Public License for more details.
 *
 * You should have received a copy of the GNU Lesser General Public License along
 * with this program.
 *
 * If not, see <https://www.gnu.org/licenses/>.
 */

// Helper for tests/test_python.py: lets python drive the C implementation.
//   py_crosscheck encode  <  records [id][len][payload...]...  >  wire frames
//   py_crosscheck decode  <  wire bytes  >  one line "<id> <payload hex>" per msg

#include <stdio.h>
#include <string.h>
#include "../src/pi-protocol.h"
#include "../src/pi-messages.h"

int main(int argc, char **argv) {
    int c;
    if (argc != 2)
        return 2;

    if (!strcmp(argv[1], "encode")) {
        uint8_t msg[2 + PI_MSG_MAX_PAYLOAD_LEN];
        uint8_t buf[1 + 2 * (PI_MAX_PACKET_LEN + 1)];
        while ((c = getchar()) != EOF) {
            msg[0] = (uint8_t)c;
            msg[1] = (uint8_t)getchar();
            if (fread(msg + 2, 1, msg[1], stdin) != msg[1])
                return 1;
            unsigned int n = piAccumulateMsg(msg, buf);
            fwrite(buf, 1, n, stdout);
        }
        return 0;
    }

    if (!strcmp(argv[1], "decode")) {
        pi_parse_states_t p = {0};
        while ((c = getchar()) != EOF) {
            if (piParse(&p, (uint8_t)c) != PI_MSG_NONE_ID) {
                uint8_t *m = *(uint8_t **)p.piMsgRx_ptr;
                printf("%u ", m[0]);
                for (int i = 0; i < m[1]; i++)
                    printf("%02x", m[2 + i]);
                printf("\n");
            }
        }
        return 0;
    }
    return 2;
}
