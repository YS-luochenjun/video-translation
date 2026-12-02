"""Reuse decoded timing facts without inheriting candidate evidence or approval."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_localizer import media, review_probes, visual_audit
from video_localizer.common import file_hash, read_json, write_json


class ReviewProbeClockReuseTests(unittest.TestCase):
    def test_moving_end_card_entry_gets_consecutive_encoded_frames_under_probe_cap(self):
        target_times = [round(index / 30, 6) for index in range(459)]
        inventory = {'text_instances': [
            {'id': 'button', 'text_role': 'scene_text', 'trajectory': [{'time': 13.8}],
             'start': 13.8, 'end': 15.3},
            *[{'id': f'overlay-{index}', 'start': index / 2, 'end': (index + 1) / 2}
              for index in range(22)],
        ], 'shots': [{'id': str(index), 'start': index / 2} for index in range(25)]}
        selected, omitted = review_probes.select_times(inventory, target_times)
        entry_times = [row['time'] for row in selected
                       if 'consecutive text entry frames around button' in row['reasons']]
        self.assertEqual(entry_times, target_times[412:417])
        self.assertEqual(len(selected), review_probes.MAX_PAIRS)
        self.assertTrue(omitted)
        self.assertEqual([selected[0]['time'], selected[-1]['time']], [0, target_times[-1]])

    def test_new_candidate_reuses_source_clock_but_decodes_changed_movie(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=project/'work/test-tmp') as temporary:
            run = Path(temporary)/'runs/clock-fixture'
            run.mkdir(parents=True)
            for name, color in [('source.mp4', 'blue'), ('after.mp4', 'yellow')]:
                media.ffmpeg(['-f', 'lavfi', '-i', f'color=c={color}:s=80x96:r=24:d=1',
                              '-c:v', 'libx264', '-pix_fmt', 'yuv420p', run/name])
            write_json(run/'run.json', {'source':'source.mp4','source_sha256':file_hash(run/'source.mp4')})
            write_json(run/'analysis/inventory.json', {'text_instances': [
                {'id': 'button', 'text_role': 'cta', 'start': 0.6, 'end': 1},
            ], 'shots': []})
            candidate = {'path':'after.mp4','sha256':file_hash(run/'after.mp4'),'plan_id':'first'}
            first = review_probes.generate(run, candidate)
            media.ffmpeg(['-f', 'lavfi', '-i', 'color=c=red:s=80x96:r=30:d=1',
                          '-c:v', 'libx264', '-pix_fmt', 'yuv420p', run/'after.mp4'])
            candidate.update(sha256=file_hash(run/'after.mp4'), plan_id='second')
            with patch.object(visual_audit, '_timestamps', wraps=visual_audit._timestamps) as decode:
                second = review_probes.generate(run, candidate)
            self.assertEqual([call.args[0] for call in decode.call_args_list], [run/'after.mp4'])
            self.assertNotEqual(first['manifest'], second['manifest'])
            self.assertFalse(second['automatic_pass'])
            self.assertFalse(second['reused'])
            manifest = read_json(run/second['manifest'])
            self.assertEqual(manifest['binding']['video_sha256'], candidate['sha256'])
            entry_pairs = [row for row in manifest['pairs']
                           if 'consecutive text entry frames around button' in row['reasons']]
            self.assertEqual([row['target_frame'] for row in entry_pairs], [16, 17, 18, 19, 20])
            self.assertEqual([row['source_frame'] for row in entry_pairs], [13, 14, 14, 15, 16])
            self.assertTrue(all(row['observation'] == 'pending' for row in entry_pairs))
