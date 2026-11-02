import pefile

pe = pefile.PE(r'C:\Users\tolga\AppData\Local\Temp\DSOClient\dlcache\dro_client64.exe')
data = open(r'C:\Users\tolga\AppData\Local\Temp\DSOClient\dlcache\dro_client64.exe', 'rb').read()

import re
m = list(re.finditer(b'invalid command ending in multi command', data))
for match in m:
    va = 0x140000000 + pe.get_rva_from_offset(match.start())
    print('String at VA:', hex(va), data[match.start():match.start()+60])
