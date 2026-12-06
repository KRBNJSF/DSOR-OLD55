"""Color the numeric part of identified R225 enchantments by their displayed quality."""
import struct


def enchantment_row_assembly():
    # R225 ends a combined row with "(value, value) (quality% quality%)".
    # Walk qualities backwards for the total (lowest constituent grade), then
    # forwards for each value. Leave existing inline markup in the list intact.
    # The buffer accommodates 960 source bytes and at most 64 tag pairs.
    return """
        test rdx,rdx
        jz original
        mov r8d,100
        xor eax,eax
        scan:
        cmp eax,960
        jae original
        cmp byte ptr [rdx+rax],0
        je measured
        inc eax
        jmp scan
        measured:
        cmp eax,5
        jb original
        lea r9,[rdx+rax-1]
        cmp byte ptr [r9],41
        jne original
        cmp byte ptr [r9-1],37
        jne original
        sub r9,2
        next_grade:
        xor r10d,r10d
        mov r11d,1
        grade:
        movzx eax,byte ptr [r9]
        sub eax,48
        cmp eax,9
        ja grade_end
        imul eax,r11d
        add r10d,eax
        imul r11d,r11d,10
        cmp r11d,1000
        ja original
        dec r9
        cmp r9,rdx
        jbe original
        jmp grade
        grade_end:
        cmp r11d,1
        je original
        cmp r10d,100
        ja original
        cmp r8d,r10d
        cmova r8d,r10d
        cmp byte ptr [r9],40
        je grades_parsed
        cmp byte ptr [r9],32
        jne original
        previous_grade:
        cmp byte ptr [r9],32
        jne separator_end
        dec r9
        cmp r9,rdx
        ja previous_grade
        jmp original
        separator_end:
        cmp byte ptr [r9],37
        jne original
        dec r9
        jmp next_grade
        grades_parsed:
        mov r10d,r8d
        mov r8,rdx
        find_value:
        cmp r8,r9
        jae original
        movzx eax,byte ptr [r8]
        cmp al,60
        je original
        sub eax,48
        cmp eax,9
        jbe value
        inc r8
        jmp find_value
        value:
        sub rsp,0x808
        mov [rsp+0x20],rcx
        lea rax,[r9+1]
        mov [rsp+0x28],rax
        mov [rsp+0x30],r9
        mov [rsp+0x38],rdx
        mov byte ptr [rsp+0x40],64
        xor eax,eax
        mov [rsp+0x48],rax
        mov rax,r9
        find_component_end:
        dec rax
        cmp rax,r8
        jbe start_copy
        cmp byte ptr [rax],32
        je find_component_end
        cmp byte ptr [rax],41
        jne start_copy
        find_component_start:
        dec rax
        cmp rax,r8
        jbe start_copy
        cmp byte ptr [rax],60
        je start_copy
        cmp byte ptr [rax],40
        jne find_component_start
        mov [rsp+0x48],rax
        start_copy:
        lea r11,[rsp+0x50]
        prefix:
        cmp rdx,r8
        je open_tag
        mov al,[rdx]
        mov [r11],al
        inc rdx
        inc r11
        jmp prefix
        open_tag:
        cmp r10d,70
        jb digits
        dec byte ptr [rsp+0x40]
        js fallback
        mov word ptr [r11],0x633c
        mov rax,0x4646303042393644
        cmp r10d,90
        jb tag
        mov rax,0x4646303037444646
        tag:
        mov [r11+2],rax
        mov byte ptr [r11+10],62
        add r11,11
        digits:
        mov al,[rdx]
        cmp al,46
        je digit
        cmp al,44
        jne check_number
        cmp byte ptr [rdx+1],48
        jb end_value
        cmp byte ptr [rdx+1],57
        jbe digit
        jmp end_value
        check_number:
        cmp al,48
        jb end_value
        cmp al,57
        ja end_value
        digit:
        mov [r11],al
        inc r11
        inc rdx
        jmp digits
        end_value:
        cmp r10d,70
        jb suffix
        mov word ptr [r11],0x2f3c
        mov byte ptr [r11+2],62
        add r11,3
        suffix:
        mov al,[rdx]
        cmp rdx,[rsp+0x30]
        jae copy_char
        cmp qword ptr [rsp+0x48],0
        je copy_char
        cmp rdx,[rsp+0x48]
        jbe copy_char
        cmp al,48
        jb copy_char
        cmp al,57
        ja copy_char
        mov r8,[rsp+0x28]
        cmp byte ptr [r8],41
        je copy_char
        xor r10d,r10d
        component_grade:
        movzx eax,byte ptr [r8]
        inc r8
        cmp al,37
        je skip_spaces
        sub eax,48
        imul r10d,r10d,10
        add r10d,eax
        jmp component_grade
        skip_spaces:
        cmp byte ptr [r8],32
        jne component_ready
        inc r8
        jmp skip_spaces
        component_ready:
        mov [rsp+0x28],r8
        jmp open_tag
        copy_char:
        mov [r11],al
        inc r11
        inc rdx
        test al,al
        jne suffix
        mov rcx,[rsp+0x20]
        lea rdx,[rsp+0x50]
        call 0xbc2bc4
        add rsp,0x808
        ret
        fallback:
        mov rdx,[rsp+0x38]
        add rsp,0x808
        original:
        jmp 0xbc2bc4
    """


def apply_enchantment_colors(pe, result, asm):
    # Only add position-independent formatter code. Every snippet runs in the original
    # caller's frame and rejoins it without allocating memory or changing item data.
    last = pe.sections[-1]
    align = lambda value, unit: (value + unit - 1) // unit * unit
    section = align(last.VirtualAddress + last.Misc_VirtualSize, pe.OPTIONAL_HEADER.SectionAlignment)
    header = last.get_file_offset() + 40
    if header + 40 > pe.sections[0].PointerToRawData or any(result[header:header + 40]):
        raise ValueError("No space for R225 tooltip section header")
    # Tint the finished display string after R225 has constructed both tooltip
    # variants. The comparison formatter reuses its temporary string storage.
    code = bytearray()

    def emit(source):
        address = section + len(code)
        code.extend(asm.asm(source, addr=address)[0])
        return address

    row = emit(enchantment_row_assembly())
    for address in (0x54E91B, 0x54E9C2, 0x54EA47, 0x54EB1F, 0x54EBA0,
                    0x54F2C0, 0x54F338):
        off = pe.get_offset_from_rva(address)
        original_call = b"\xe8" + struct.pack("<i", 0xbc2bc4 - address - 5)
        if result[off:off+5] != original_call:
            raise ValueError(f"Unexpected localized tooltip call at {address:#x}")
        result[off:off+5] = b"\xe8" + struct.pack("<i", row - address - 5)

    # QualityLookup normally compares interned modifier names. Extra rows
    # can distinguish relative and absolute values sharing that name. Keep
    # the mode beside the saved 32-bit rarity in its 8-byte argument slot.
    def replace_branch(address, expected, instructions):
        off = pe.get_offset_from_rva(address)
        original = bytes.fromhex(expected)
        if result[off:off+len(original)] != original:
            raise ValueError(f"Unexpected R225 quality lookup at {address:#x}")
        target = emit(instructions)
        jump = b"\xe9" + struct.pack("<i", target - address - 5)
        result[off:off+len(original)] = jump.ljust(len(original), b"\x90")

    replace_branch(0x7C301D, "488bc84c8b08", """
        mov r8b,[rax+0x12]
        mov [rbp+0x54],r8b
        mov rcx,rax
        mov r9,[rax]
        jmp 0x7c3023
    """)
    # Alias names start with "~A" or "~R". All pointers here are those
    # of StringAtoms. Stop on the terminator, including for empty names.
    replace_branch(0x7C3135, "48394db00f858f000000", """
        mov r8,[rbp-0x50]
        cmp r8,rcx
        je 0x7c313f
        test rcx,rcx
        jz 0x7c31ce
        test r8,r8
        jz 0x7c31ce
        cmp byte ptr [rcx],126
        jne 0x7c31ce
        mov r9b,82
        cmp byte ptr [rbp+0x54],0
        je check_mode
        mov r9b,65
        check_mode:
        cmp byte ptr [rcx+1],r9b
        jne 0x7c31ce
        lea r9,[rcx+2]
        check_name:
        mov r10b,[r9]
        cmp r10b,[r8]
        jne 0x7c31ce
        test r10b,r10b
        je 0x7c313f
        inc r9
        inc r8
        jmp check_name
    """)

    file_alignment = pe.OPTIONAL_HEADER.FileAlignment
    raw = align(len(result),file_alignment)
    size = align(len(code),file_alignment)
    result.extend(bytes(raw-len(result))+code+bytes(size-len(code)))
    struct.pack_into("<8sIIIIIIHHI",result,header,b".eqcolor",len(code),section,size,raw,0,0,0,0,0x60000020)
    struct.pack_into("<H",result,pe.FILE_HEADER.get_field_absolute_offset("NumberOfSections"),len(pe.sections)+1)
    struct.pack_into("<I",result,pe.OPTIONAL_HEADER.get_field_absolute_offset("SizeOfImage"),
                     align(section+len(code),pe.OPTIONAL_HEADER.SectionAlignment))
    struct.pack_into("<I",result,pe.OPTIONAL_HEADER.get_field_absolute_offset("SizeOfCode"),
                     pe.OPTIONAL_HEADER.SizeOfCode+size)

if __name__ == "__main__":
    import argparse
    from pathlib import Path

    import pefile
    from keystone import Ks, KS_ARCH_X86, KS_MODE_64

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = bytearray(args.source.read_bytes())
    pe = pefile.PE(data=bytes(result), fast_load=True)
    if pe.FILE_HEADER.Machine != 0x8664:
        parser.error("an R225 x64 client is required")
    apply_enchantment_colors(pe, result, Ks(KS_ARCH_X86, KS_MODE_64))
    with args.output.open("xb") as stream:
        stream.write(result)
