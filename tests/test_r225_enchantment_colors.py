"""Exercise the R225 formatter without distributing any client assets."""
import pytest

from dso_server.tools.r225_enchantment_colors import enchantment_row_assembly


@pytest.mark.parametrize("row,expected", [
    ("73.663% damage (100%)", "<cFFD700FF>73.663</>% damage (100%)"),
    ("147.327% damage (73.663, 73.663) (100% 100%)",
     "<cFFD700FF>147.327</>% damage (<cFFD700FF>73.663</>, <cFFD700FF>73.663</>) (100% 100%)"),
    ("22 Armor (3, 9, 10) (69% 89% 100%)",
     "22 Armor (3, <cD69B00FF>9</>, <cFFD700FF>10</>) (69% 89% 100%)"),
    ("10 damage (101%)", "10 damage (101%)"),
])
def test_enchantment_row(row, expected):
    ks = pytest.importorskip("keystone")
    uc = pytest.importorskip("unicorn")
    from unicorn import x86_const as reg

    start, source, stack = 0x100000, 0x200000, 0x300000
    renderer = 0xbc2bc4
    asm = ks.Ks(ks.KS_ARCH_X86, ks.KS_MODE_64)
    code, _ = asm.asm(enchantment_row_assembly(), addr=start)
    cpu = uc.Uc(uc.UC_ARCH_X86, uc.UC_MODE_64)
    for address in (start, source, stack, renderer & ~4095):
        cpu.mem_map(address, 4096)
    cpu.mem_write(start, bytes(code))
    cpu.mem_write(source, row.encode() + b"\0")
    cpu.reg_write(reg.UC_X86_REG_RDX, source)
    cpu.reg_write(reg.UC_X86_REG_RSP, stack + 4088)
    cpu.emu_start(start, renderer, count=20000)
    assert cpu.reg_read(reg.UC_X86_REG_RIP) == renderer
    result = cpu.reg_read(reg.UC_X86_REG_RDX)
    assert bytes(cpu.mem_read(result, len(expected) + 1)) == expected.encode() + b"\0"
