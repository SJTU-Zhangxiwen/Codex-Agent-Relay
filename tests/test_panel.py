"""Progress-panel contract on real stdio: chat bindings, room switcher and global overview."""
import asyncio
import tempfile
import unittest
from test_stdio import client
from relay.panel import URI, MIME


class PanelWire(unittest.IsolatedAsyncioTestCase):
    async def test_two_chats_same_workspace(self):
        with tempfile.TemporaryDirectory() as wd:
            async with client(wd) as (session, _):
                async def invoke(chat, name, **args):
                    out = await session.call_tool(name, args, meta={'openai/session': chat} if chat else None)
                    self.assertFalse(out.isError, out.content)
                    return out.structuredContent
                tool = next(t for t in (await session.list_tools()).tools if t.name == 'open_progress_panel')
                self.assertEqual(tool.meta['ui']['resourceUri'], URI)
                self.assertEqual(tool.meta['openai/ui']['entrypoints'], [{'type': 'thread'}])
                self.assertNotIn('ctx', tool.inputSchema['properties'])
                resource, = (await session.read_resource(URI)).contents
                self.assertEqual(resource.mimeType, MIME)
                self.assertIn('panel_snapshot', resource.text)
                self.assertIn('room-select', resource.text)
                rooms = [(await invoke(c, 'open_room', workspace=wd, goal=c))['id'] for c in ['A', 'B']]
                for chat, room in zip('AB', rooms):
                    snap = await invoke(chat, 'open_progress_panel')
                    self.assertEqual((snap['scope'], snap['bound'], snap['room_id'], snap['bound_room_id']), ('room', True, room, room))
                    self.assertEqual({r['id'] for r in snap['rooms']}, set(rooms))
                job = await invoke('A', 'dispatch', room_id=rooms[0], agent='antigravity', task='private-to-A')
                job_b = await invoke('B', 'dispatch', room_id=rooms[1], agent='claude', task='private-to-B')
                states = set()
                for _ in range(60):
                    data = await invoke('A', 'panel_snapshot', room_id=rooms[0]); row, = data['runs']
                    self.assertEqual(row['id'], job['id']); states.add(row['state'])
                    if row['state'] == 'done': break
                    await asyncio.sleep(.1)
                self.assertTrue({'done', 'running'} <= states, states)
                # Default snapshot for chat B stays on B's bound room.
                snap_b = await invoke('B', 'panel_snapshot')
                self.assertEqual((snap_b['scope'], snap_b['bound'], snap_b['room_id']), ('room', True, rooms[1]))
                self.assertNotIn('private-to-A', str(snap_b))
                # Chat B can inspect room A read-only without overwriting its own binding.
                b_view_a = await invoke('B', 'panel_snapshot', room_id=rooms[0])
                self.assertEqual((b_view_a['scope'], b_view_a['bound'], b_view_a['room_id'], b_view_a['bound_room_id']),
                                 ('room', False, rooms[0], rooms[1]))
                self.assertEqual([r['id'] for r in b_view_a['runs']], [job['id']])
                self.assertEqual((await invoke('B', 'panel_snapshot'))['room_id'], rooms[1])
                # Global overview aggregates all rooms and runs while preserving bound_room_id.
                global_b = await invoke('B', 'panel_snapshot', scope='all')
                self.assertEqual((global_b['scope'], global_b['bound'], global_b['room_id'], global_b['bound_room_id']),
                                 ('all', False, None, rooms[1]))
                self.assertEqual({r['id'] for r in global_b['rooms']}, set(rooms))
                self.assertEqual({r['id'] for r in global_b['runs']}, {job['id'], job_b['id']})
                self.assertEqual({r['room_id'] for r in global_b['runs']}, set(rooms))
                # Re-opening without host session falls back to global overview instead of an unbound dead-end.
                anon_open = await invoke(None, 'open_progress_panel')
                self.assertEqual((anon_open['scope'], anon_open['bound'], anon_open['room_id']), ('all', False, None))
                self.assertEqual({r['id'] for r in anon_open['rooms']}, set(rooms))
                self.assertEqual({r['id'] for r in anon_open['runs']}, {job['id'], job_b['id']})
                # Explicit room selection still opens that room directly.
                anon_room = await invoke(None, 'open_progress_panel', room_id=rooms[0])
                self.assertEqual((anon_room['scope'], anon_room['bound'], anon_room['room_id']), ('room', True, rooms[0]))
                # Unknown room returns empty runs but still exposes selectable rooms.
                missing = await invoke(None, 'panel_snapshot', room_id='room_missing')
                self.assertEqual((missing['scope'], missing['bound'], missing['room_id'], missing['runs']), ('room', False, None, []))
                self.assertEqual({r['id'] for r in missing['rooms']}, set(rooms))
            async with client(wd) as (session, _):
                self.assertEqual((await invoke('B', 'panel_snapshot'))['room_id'], rooms[1])
