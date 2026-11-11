import json
import unittest

from team_runtime.calendar_source import CalendarSource
from team_runtime.sources import SourceCoverageError


class CalendarTests(unittest.TestCase):
    def test_discovery_pagination_updates_and_absence_only_after_complete_scan(self):
        class Client:
            version = 1
            calls = []

            def read(self, tool, args, **identity):
                self.calls.append((tool, args, identity))
                if tool.endswith('list_calendars'):
                    if args.get('next_page_token'):
                        return {'calendars': [{'id': 'shared', 'summary': 'Shared'}]}
                    return {'calendars': [{'id': 'primary@example.test', 'primary': True}], 'next_page_token': 'cal2'}
                if args['calendar_id'] == 'shared':
                    return {'events': []}
                if args.get('next_page_token'):
                    return {'events': [{'id': 'b', 'summary': 'second'}] if self.version == 1 else []}
                return {'events': [{'id': 'a', 'summary': str(self.version)}], 'next_page_token': 'events2'}

        client = Client()
        source = CalendarSource('cal', 'work', {'link_id': 'pinned', 'primary_calendar_id': 'primary@example.test'}, client)
        first = source.poll(None)
        self.assertEqual(json.loads(first.cursor)['calendars_discovered'], 2)
        self.assertEqual(json.loads(first.cursor)['calendars_pending'], 1)
        second = source.poll(first.cursor)
        self.assertEqual(json.loads(second.cursor)['calendars_pending'], 0)
        self.assertTrue(all(i == {'expected_email': 'primary@example.test'} for _, _, i in client.calls))
        self.assertTrue(all(args['link_id'] == 'pinned' for _, args, _ in client.calls))
        client.version = 2
        third = source.poll(second.cursor)
        self.assertFalse(any(e.payload['change'] == 'not_returned_in_completed_window' for e in third.events))
        fourth = source.poll(third.cursor)
        removed = [e.payload['event_id'] for e in fourth.events if e.payload['change'] == 'not_returned_in_completed_window']
        self.assertEqual(removed, ['b'])
        fifth = source.poll(fourth.cursor)
        self.assertEqual(fifth.events, ())

    def test_wrong_account_is_rejected(self):
        class Client:
            def read(self, *args, **kwargs):
                return {'calendars': [{'id': 'wrong', 'primary': True}]}
        source = CalendarSource('cal', 'work', {'link_id': 'pinned', 'primary_calendar_id': 'expected'}, Client())
        with self.assertRaises(SourceCoverageError):
            source.poll(None)
