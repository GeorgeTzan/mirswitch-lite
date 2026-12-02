"""System EEPROM: SONiC's own TlvInfo decoder over the file written before boot."""
from sonic_platform_base.sonic_eeprom.eeprom_tlvinfo import TlvInfoDecoder

from . import mirstate


class Eeprom(TlvInfoDecoder):
    def __init__(self):
        super().__init__(mirstate.EEPROM_PATH, 0, "", True)
