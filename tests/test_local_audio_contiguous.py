"""Continuous dubbed narration must not resurrect original speech at joins/EOF."""
import json
import shutil
import tempfile
import types
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import numpy as np
from video_localizer import local_audio
from video_localizer.common import WorkflowError, file_hash


class ContinuousNarrationTest(unittest.TestCase):
    def test_tempo_requires_evidence_and_rejects_extremes_without_clamping(self):
        for factor in (.1, 10):
            with self.subTest(factor=factor), self.assertRaisesRegex(WorkflowError, 'local mixer range'):
                local_audio.narration_tempo({'id': 'line', 'tempo': {'factor': factor, 'evidence': 'anchor'}}, 1, 1)
        with self.assertRaisesRegex(WorkflowError, 'local mixer range'):
            local_audio.narration_tempo({'id': 'line'}, 10, 1)
        with self.assertRaisesRegex(WorkflowError, 'requires evidence'):
            local_audio.narration_tempo({'id': 'line', 'tempo': {'factor': .8, 'evidence': ' '}}, 1, 2)
        speed, timing = local_audio.narration_tempo({'id': 'line'}, 1, 2)
        self.assertEqual(speed, 1)
        self.assertEqual(timing['selection'], 'unchanged')

    def test_fades_are_outside_source_removal_and_preserve_long_gaps(self):
        rate = 1000
        original = np.full((2000, 2), .4, dtype=np.float32)
        stem = np.full_like(original, .1)
        bed, blend, transitions = local_audio.background_mix(original, stem, rate, [(200, 500), (510, 800), (1300, 2000)])
        np.testing.assert_allclose(bed[200:800], stem[200:800])
        np.testing.assert_allclose(bed[1300:], stem[1300:])
        np.testing.assert_array_equal(bed[920:1180], original[920:1180])
        self.assertEqual(blend[199], 1)
        self.assertEqual(blend[800], 1)
        self.assertTrue(any(item['direction'] == 'keep_stem_short_gap' for item in transitions))

    def test_voice_limiter_does_not_attenuate_background(self):
        rate = 8000
        bed = np.full((rate, 2), .6, dtype=np.float32)
        voice = np.zeros_like(bed)
        voice[2000:4000] = .8
        result, envelope = local_audio.voice_only_limit(bed, voice, rate)
        self.assertLessEqual(float(np.max(np.abs(result))), .986)
        np.testing.assert_array_equal(result[:2000], bed[:2000])
        np.testing.assert_array_equal(result[4000:], bed[4000:])
        np.testing.assert_allclose(result - voice * envelope[:, None], bed, atol=1e-7)
        self.assertLess(float(envelope[3000]), .5)

    def test_checks_bed_before_target_voice_can_mask_dropout(self):
        rate = 1000
        source = np.tile([.18, .12], (2000, 1))
        bed = source.copy()
        bed[500:1000] = .001
        bed[1000:1250] = [.05, .05]
        report = local_audio.background_continuity(source, bed, rate, [(250, 1250)])
        self.assertTrue(report['review_required'])
        self.assertEqual([(item['start_seconds'], item['end_seconds'], item['flags'])
                          for item in report['review_intervals']],
                         [(0.5, 1.0, ['active_source_near_silent_bed', 'stereo_component_attenuated']),
                          (1.0, 1.25, ['stereo_component_attenuated'])])
        self.assertFalse(local_audio.background_continuity(source, bed, rate, [(0, 500)])['review_required'])
        silent = np.zeros_like(source)
        self.assertFalse(local_audio.background_continuity(silent, silent, rate, [(0, 2000)])['review_required'])

    def test_background_screen_covers_short_window_tails_and_reports_each_window(self):
        rate = 1000
        source = np.full((600, 2), .2)
        bed = source.copy()
        bed[500:] = 0
        report = local_audio.background_continuity(source, bed, rate, [(0, 200), (250, 600)])
        self.assertEqual([window['flagged_seconds'] for window in report['source_speech_windows']], [0, .1])
        self.assertEqual([(item['start_seconds'], item['end_seconds']) for item in report['review_intervals']], [(.5, .6)])

    def test_preserves_loud_background_even_when_voice_has_no_headroom(self):
        bed = np.array([[.999, -.999], [.2, -.2]], dtype=np.float32)
        voice = np.array([[.5, -.5], [-.1, .1]], dtype=np.float32)
        result, envelope = local_audio.voice_only_limit(bed, voice, 1000)
        np.testing.assert_array_equal(result[0], bed[0])
        self.assertEqual(envelope[0], 0)

    def test_balance_raises_masked_voice_with_bounded_smooth_music_duck(self):
        rate = 8000
        time = np.arange(rate * 2) / rate
        bed = np.repeat((.25 * np.sin(2 * np.pi * 180 * time))[:, None], 2, axis=1)
        voice = np.zeros_like(bed)
        voice[rate//2:rate*3//2] = .08 * np.sin(2*np.pi*480*time[rate//2:rate*3//2])[:, None]
        result, _, report = local_audio.balance_voice(bed, voice, rate)
        self.assertLess(report['before']['voice_over_background_db'], 0)
        self.assertGreater(report['after']['voice_over_background_db'], 0)
        self.assertLessEqual(report['maximum_background_duck_db'], 4)
        self.assertLessEqual(report['automatic_voice_gain_db'], 9)
        self.assertLessEqual(float(np.max(np.abs(result))), .986)
        np.testing.assert_array_equal(result[:rate//4], bed[:rate//4])
        np.testing.assert_array_equal(result[-rate//4:], bed[-rate//4:])

    def test_balance_preserves_already_clear_voice_and_silent_background(self):
        rate = 8000
        bed = np.full((rate, 2), .02)
        voice = np.full_like(bed, .2)
        for background in (bed, np.zeros_like(bed)):
            mixed, _, report = local_audio.balance_voice(background, voice, rate)
            np.testing.assert_allclose(mixed, background + voice)
            self.assertEqual(report['automatic_voice_gain_db'], 0)
            self.assertEqual(report['maximum_background_duck_db'], 0)
            self.assertFalse(report['review_required'])

    def test_balance_reports_quiet_bed_under_clear_voice_without_changing_gain(self):
        rate = 1000
        bed = np.full((rate, 2), .1)
        bed[250:500] = .01
        bed[500:750] = 0
        voice = np.full_like(bed, .3)
        result, _, report = local_audio.balance_voice(bed, voice, rate)
        self.assertEqual(report['quiet_background_intervals'], [
            {'start_seconds': .25, 'end_seconds': .5, 'background_rms_dbfs': -40.,
             'voice_over_background_db': 29.54},
            {'start_seconds': .5, 'end_seconds': .75, 'background_rms_dbfs': None,
             'voice_over_background_db': None},
        ])
        self.assertEqual(report['maximum_background_duck_db'], 0)
        np.testing.assert_allclose(result, bed + voice)

    def test_source_relative_profile_preserves_balance_inside_range(self):
        rate = 1000
        bed = np.full((rate, 2), .1)
        voice = np.full_like(bed, .12)
        profile = {'evidence': 'Fixture source balance', 'voice_rms_range_dbfs': [-20, -16],
                   'background_rms_range_dbfs': [-24, -18], 'voice_over_background_range_db': [0, 4]}
        result, _, report = local_audio.balance_voice(bed, voice, rate, profile)
        np.testing.assert_allclose(result, bed + voice)
        self.assertEqual(report['automatic_voice_gain_db'], 0)
        self.assertEqual(report['level_profile_issues_after'], [])

    def test_source_relative_profile_corrects_loud_voice_and_flags_missing_bed(self):
        rate = 1000
        bed = np.full((rate, 2), .001)
        voice = np.full_like(bed, .4)
        profile = {'evidence': 'Fixture source balance', 'voice_rms_range_dbfs': [-20, -14],
                   'background_rms_range_dbfs': [-28, -18], 'voice_over_background_range_db': [0, 10]}
        _, _, report = local_audio.balance_voice(bed, voice, rate, profile)
        self.assertLess(report['automatic_voice_gain_db'], 0)
        self.assertEqual(report['maximum_background_duck_db'], 0)
        self.assertEqual(report['before']['background'], report['after']['background'])
        self.assertEqual({issue['range'] for issue in report['level_profile_issues_after']},
                         {'background_rms_range_dbfs', 'voice_over_background_range_db'})
        self.assertTrue(report['review_required'])

    def test_detects_background_above_source_mix(self):
        rate = 1000
        source = np.full((rate, 2), .04)
        bed = np.full_like(source, .2)
        report = local_audio.background_continuity(source, bed, rate, [(0, rate)])
        self.assertEqual(report['review_intervals'][0]['flags'], ['bed_exceeds_source_mix'])

    def test_source_relative_profile_reduces_excessive_background_without_fixed_margin(self):
        rate = 1000
        bed = np.full((rate, 2), .25)
        voice = np.full_like(bed, .14)
        profile = {'evidence': 'Fixture source balance', 'background_rms_range_dbfs': [-20, -15]}
        _, _, report = local_audio.balance_voice(bed, voice, rate, profile)
        self.assertEqual(report['automatic_voice_gain_db'], 0)
        self.assertGreater(report['maximum_background_duck_db'], 0)
        self.assertLess(report['after']['background']['rms_dbfs'], report['before']['background']['rms_dbfs'])
        self.assertIsNone(report['target_voice_over_background_db'])

    def test_encoded_mix_contains_no_original_at_adjacent_join_or_eof(self):
        with tempfile.TemporaryDirectory() as tmp:
            run=Path(tmp);(run/'inputs').mkdir();(run/'analysis').mkdir()
            source=run/'inputs/source.mp4';source.write_bytes(b'fixture source')
            original=run/'inputs/original.wav';bed=run/'inputs/bed.wav';voice=run/'inputs/voice.wav'
            rate=8000
            local_audio.save(original,np.full((rate*2,2),.4,dtype=np.float32),rate)
            local_audio.save(bed,np.full((rate*2,2),.1,dtype=np.float32),rate)
            local_audio.save(voice,np.full((rate//5,2),.05,dtype=np.float32),rate)
            lines=[{'id':f'a{i+1}','start':i,'end':i+1,'target_text':'fixture','voice':{'path':'inputs/voice.wav','sha256':file_hash(voice)}} for i in range(2)]
            lines[1]['level_profile'] = {'evidence': 'Known fixture voice and background amplitudes',
                                         'voice_rms_range_dbfs': [-29, -25],
                                         'background_rms_range_dbfs': [-22, -18]}
            plan={'source_sha256':file_hash(source),'background':{'path':'inputs/bed.wav','sha256':file_hash(bed)},'lines':lines}
            (run/'inputs/narration-plan.json').write_text(json.dumps(plan))
            (run/'analysis/inventory.json').write_text(json.dumps({'speech_segments':lines}))
            filters = []
            def encode(args):
                filters.append(args[args.index('-af')+1])
                shutil.copyfile(args[args.index('-i')+1],args[-1])
            with patch.object(local_audio,'source_track',return_value=original),patch.object(local_audio.workflow,'source_path',return_value=source),patch.object(local_audio.captions,'validate_spoken_copy'),patch.object(local_audio.media,'command',return_value=types.SimpleNamespace(stdout='test encoder')),patch.object(local_audio.media,'ffmpeg',side_effect=encode):
                result=local_audio.mix.__wrapped__(run)
                reused=local_audio.mix.__wrapped__(run)
            samples,_=local_audio.pcm(run/result['path'])
            # The original .4 signal is distinguishable from bed .1 + dub .05.
            # Check the saved WAV, including every sample at joins and true EOF.
            self.assertLess(float(samples.max()),.35)
            self.assertGreater(float(samples.min()),.06)
            self.assertAlmostEqual(float(samples[-1,0]),.1,places=3)
            provenance = json.loads((run/result['path']).with_name('provenance.json').read_text())
            self.assertEqual(result['source_level_baseline'], provenance['source_level_baseline'])
            self.assertEqual(reused['source_level_baseline'], result['source_level_baseline'])
            self.assertTrue(reused['reused'])
            self.assertFalse(result['background_continuity_review_required'])
            self.assertTrue(all('speech_balance' in line for line in provenance['lines']))
            self.assertIn('loudnorm', filters[0])
            self.assertNotIn('loudnorm', filters[1])
            self.assertEqual(provenance['lines'][1]['speech_balance']['level_profile_issues_after'], [])

            local_audio.save(voice, np.full((rate * 3 // 100, 2), .05, dtype=np.float32), rate)
            for line in lines:
                line['voice']['sha256'] = file_hash(voice)
            (run/'inputs/narration-plan.json').write_text(json.dumps(plan))
            with patch.object(local_audio, 'source_track', return_value=original), \
                 patch.object(local_audio.workflow, 'source_path', return_value=source), \
                 patch.object(local_audio.captions, 'validate_spoken_copy'), \
                 patch.object(local_audio.media, 'command', return_value=types.SimpleNamespace(stdout='test encoder')), \
                 patch.object(local_audio.media, 'ffmpeg') as encode_short:
                with self.assertRaisesRegex(WorkflowError, 'Voice take too short for a1'):
                    local_audio.mix.__wrapped__(run)
                encode_short.assert_not_called()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_real_mix_speeds_up_and_slows_down_only_narration(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = Path(temporary)
            (run/'inputs').mkdir()
            (run/'analysis').mkdir()
            source = run/'inputs/source.mp4'
            source.write_bytes(b'fixture source')
            original, bed, voice = (run/'inputs'/name for name in ('original.wav', 'bed.wav', 'voice.wav'))
            rate = 48000
            voice_duration = 1.27
            voice_time = np.arange(round(rate * voice_duration)) / rate
            signal = np.repeat((.1 * np.sin(2*np.pi*440*voice_time))[:, None], 2, axis=1)
            local_audio.save(voice, signal, rate)
            local_audio.save(original, np.full((rate*3, 2), .2), rate)
            local_audio.save(bed, np.full((rate*3, 2), .1), rate)
            lines = [
                {'id': 'first', 'start': 0, 'end': 1.08, 'target_text': 'first'},
                {'id': 'second', 'start': 1.08, 'end': 2.88, 'target_text': 'second',
                 'source_removal': {'start': 1.24, 'end': 2.60, 'evidence': 'Fixture source speech without adjacent gaps'},
                 'tempo': {'factor': .8, 'evidence': 'Fixture scene cue after 1.59 seconds of narration'}},
            ]
            for line in lines:
                line['voice'] = {'path': 'inputs/voice.wav', 'sha256': file_hash(voice)}
            plan = {'source_sha256': file_hash(source),
                    'background': {'path': 'inputs/bed.wav', 'sha256': file_hash(bed)}, 'lines': lines}
            (run/'inputs/narration-plan.json').write_text(json.dumps(plan))
            speech = [lines[0], {**lines[1], 'start': 1.24, 'end': 2.60}]
            (run/'analysis/inventory.json').write_text(json.dumps({'speech_segments': speech}))
            with patch.object(local_audio, 'source_track', return_value=original), \
                 patch.object(local_audio.workflow, 'source_path', return_value=source), \
                 patch.object(local_audio.captions, 'validate_spoken_copy'):
                result = local_audio.mix.__wrapped__(run)
            provenance = json.loads((run/result['path']).with_name('provenance.json').read_text())
            self.assertEqual(provenance['music_time_scale'], 1)
            self.assertEqual(provenance['source_removal_windows_samples'][-1], [round(rate*1.24), round(rate*2.60)])
            samples, _ = local_audio.pcm(run/result['path'])
            self.assertEqual(len(samples), rate*3)
            for record, factor in zip(provenance['lines'], (1.27, .8), strict=True):
                with self.subTest(factor=factor):
                    self.assertAlmostEqual(record['atempo'], factor)
                    timing = record['tempo_fit']
                    self.assertAlmostEqual(timing['trimmed_seconds'], voice_duration)
                    self.assertAlmostEqual(timing['rendered_seconds'], voice_duration/factor, delta=.045)
                    self.assertLess(timing['rendered_seconds'], record['end']-record['start'])
                    aligned, aligned_rate = local_audio.pcm(run/record['aligned']['path'])
                    frequency = np.argmax(np.abs(np.fft.rfft(aligned[:, 0]))) * aligned_rate / len(aligned)
                    self.assertAlmostEqual(frequency, 440, delta=3)
            self.assertEqual(provenance['lines'][1]['tempo_fit']['evidence'], lines[1]['tempo']['evidence'])


if __name__=='__main__':unittest.main()
