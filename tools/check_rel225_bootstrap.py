import argparse
import os,runpy,unittest
from unittest.mock import Mock
os.environ['DSO_COMMAND_IDS']='docs/command_ids_rel225_13.json'
os.environ['DSO_SKILL_HIT_MARKER_BITS']='0'
os.environ['DSO_EVENT_SCHEDULE']='data/events_rel225_13.json'
runpy.run_path('run.py')['load_package']()
from dso_server.tests.fixtures.characters import character_profile,character_server
from dso_server.runtime.transport import Session
parser=argparse.ArgumentParser(description='Build and round-trip a release225 bootstrap without opening a game socket. Does not validate client field layouts.')
parser.add_argument('--map',default='a0200_kingscity')
parser.add_argument('--class-id',type=int,default=1)
args=parser.parse_args()
case=unittest.TestCase()
try:
 server=character_server(case,(character_profile(level=1,map_id=args.map,class_id=args.class_id),))
 session=Session(('127.0.0.1',40993),Mock())
 session.gameplay_character=server.character_selection.active_character
 session.gameplay_map=args.map
 state=server._resolve_initialization_character(session)
 for name in ['_resolve_initialization_inventory','_encode_initialization_new_player','_resolve_initialization_talents']:
  print(name);getattr(server,name)(state)
 server._resolve_initialization_persistent_effects(session,state)
 server._resolve_initialization_vitals(state)
 server._apply_initialization_state(session,state)
 from dso_server.services.player_init_world import PlayerInitializationWorld
 from dso_server.protocol.player_init_protocol import ExitInfo,encode_player_init_prefix,decode_player_init_prefix
 world=server._load_initialization_world(session,state)
 commands=server._build_initialization_commands(session,state,world)
 assert all(command.command_id != 65535 for command in commands)
 packet,bits=encode_player_init_prefix(commands,include_terminator=True)
 decoded,consumed=decode_player_init_prefix(packet,bits)
 assert consumed==bits
 assert len(decoded)==len(commands)
 print('BOOTSTRAP OK',len(commands),'commands',bits,'bits')
finally:case.doCleanups()
