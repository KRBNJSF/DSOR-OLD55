"""Static release225_13 command recovery. Requires pefile and capstone."""
import argparse
import ast
import pefile,re,struct,bisect,json,hashlib
from capstone import Cs,CS_ARCH_X86,CS_MODE_64
from capstone.x86 import X86_OP_IMM,X86_OP_MEM,X86_REG_RIP
from pathlib import Path
parser=argparse.ArgumentParser(description='Recover x64 command vtables; does not prove wire-layout compatibility.')
parser.add_argument('executable',type=Path)
args=parser.parse_args()
if b'release225_13' not in args.executable.read_bytes():
 parser.error('This recovery profile only supports release225_13')
p=pefile.PE(str(args.executable)); b=p.get_memory_mapped_image(); base=p.OPTIONAL_HEADER.ImageBase
md=Cs(CS_ARCH_X86,CS_MODE_64); md.detail=True
ranges=sorted((e.struct.BeginAddress,e.struct.EndAddress) for e in p.DIRECTORY_ENTRY_EXCEPTION); starts=[a for a,z in ranges]
def fn(va):
 r=va-base; i=bisect.bisect_right(starts,r)-1
 if i>=0 and r<ranges[i][1]:
  a,z=ranges[i]; return list(md.disasm(b[a:z],base+a))
 code=[]
 if 0<=r<len(b):
  for x in md.disasm(b[r:r+256],va):
   code.append(x)
   if x.mnemonic in ('ret','jmp'):break
 return code
def target(ins):
 for o in ins.operands:
  if o.type==X86_OP_MEM and o.mem.base==X86_REG_RIP:return ins.address+ins.size+o.mem.disp
 return None
def ident(v):
 r=v-base
 if not 0<=r<len(b)-120:return None
 ptr=struct.unpack_from('<Q',b,r+24)[0]; k=ptr-base
 if 0<=k<len(b)-6:
  s=b[k:k+8]
  if s[0]==0xb8 and s[5]==0xc3:
   n=struct.unpack_from('<I',s,1)[0]
   if 0<n<2048:return n
 return None
names={base+m.start():m.group()[:-1].decode() for m in re.finditer(rb'(?:[A-Za-z_][A-Za-z0-9_]*::)*[A-Za-z_][A-Za-z0-9_]*Command\x00',b)}
text=p.sections[0]; a=text.VirtualAddress; z=a+text.Misc_VirtualSize
out={}; missing={}
for m in re.finditer(rb'[\x48\x4c]\x8d[\x05\x0d\x15\x1d\x25\x2d\x35\x3d]....',b[a:z],re.S):
 r=a+m.start(); dst=base+r+7+struct.unpack_from('<i',b,r+3)[0]
 if dst not in names:continue
 ins=fn(base+r); creator=None
 for x in ins:
  if x.mnemonic=='lea' and x.op_str.startswith('r9,'):creator=target(x)
 if not creator:continue
 seen=set(); candidates={}
 def walk(v,depth):
  if v in seen or depth>3:return
  seen.add(v)
  code=fn(v)
  for x in code:
   if x.mnemonic=='lea':
    t=target(x)
    if t:
     n=ident(t)
     if n and (t not in candidates or depth < candidates[t][1]):candidates[t]=(n,depth)
  calls=[x.operands[0].imm for x in code if x.mnemonic in ('call','jmp') and x.operands and x.operands[0].type==X86_OP_IMM]
  for t in calls:walk(t,depth+1)
 walk(creator,0)
 if candidates:
  closest=min(d for n,d in candidates.values())
  candidates={v:n for v,(n,d) in candidates.items() if d==closest}
 if len(candidates)==1:
  vt,n=next(iter(candidates.items())); out[names[dst]]={'id':n,'vtable':hex(vt),'creator':hex(creator)}
 else:missing[names[dst]]={hex(v):n for v,n in candidates.items()}
missing={k:v for k,v in missing.items() if k not in out}
serializers={}
for name,record in out.items():
 vt=int(record['vtable'],16)-base
 serializers[name]={}
 for label,slot in [('encode',4),('decode',5)]:
  address=struct.unpack_from('<Q',b,vt+slot*8)[0]
  serializers[name][label]={'address':hex(address),'instructions':[f'{x.address:#x}: {x.mnemonic} {x.op_str}' for x in fn(address)]}
Path('docs/client_rel225_13_serializers.json').write_text(json.dumps(serializers,indent=2)+'\n')
Path('docs/command_ids_rel225_13.json').write_text(json.dumps(dict(sorted(out.items())),indent=2)+'\n')
modern=json.loads(Path('docs/command_ids_rel261_1024.json').read_text())
changes={name:{'rel225_13':record['id'],'rel261_1024':modern[name]['id'] if isinstance(modern[name],dict) else modern[name]} for name,record in out.items() if name in modern and record['id'] != (modern[name]['id'] if isinstance(modern[name],dict) else modern[name])}
short={name.split('::')[-1]:record['id'] for name,record in out.items()}
references=[]
for source in Path('protocol').glob('*.py'):
 for node in ast.walk(ast.parse(source.read_text(encoding='utf-8-sig'))):
  if isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id=='command_id' and node.args and isinstance(node.args[0],ast.Constant):
   name=node.args[0].value
   references.append({'source':str(source),'line':node.lineno,'class':name,'id':out[name]['id'] if name in out else short.get(name.split('::')[-1]),'layout_verified':False})
Path('docs/client_rel225_13_audit.json').write_text(json.dumps({'sha256':hashlib.sha256(args.executable.read_bytes()).hexdigest(),'revision':'release225_13','recovered':len(out),'unresolved_creators':missing,'layout_compatibility_verified':False,'id_changes':changes,'server_command_references':references},indent=2)+'\n')
print('Recovered',len(out),'unresolved',len(missing)); print(list(missing))
