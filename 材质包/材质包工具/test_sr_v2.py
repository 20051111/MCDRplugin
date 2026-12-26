"""Offline unit checks for V2. No game files or GPU required."""
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image
import torch

from mc_upscale import Scale2xUpscaler, quantize_palette
from predict_sr_v2 import upscale
from sr_v2 import Data, metrics
from train_sr_v2 import (configurations, load, read_json, search, train, write_json)


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        rng = np.random.default_rng(11)
        rows = []
        for i in range(8):
            name = 'block/stone' if i % 2 else 'item/example'
            x = rng.integers(0, 256, (16, 16, 4), dtype=np.uint8)
            x[4:8, 4:8] = x[3, 3]
            y = x.repeat(2, 0).repeat(2, 1)
            rows.append(('assets/test/textures/' + name + '.png', x, y))
        cls.data = Data(rows, torch.device('cpu'))
        cls.image = Image.fromarray(rows[0][1])
        cls.plan = dict(run='unit', goals=[1, 2, 3], views=1, batch=4,
                        patience=5, smoke=True, amp=False)

    def test_transform_and_baseline(self):
        ids = torch.arange(8)
        x, n, y = self.data.batch(ids, 'nearest', torch.Generator().manual_seed(11))
        self.assertTrue(torch.equal(n, y))
        self.assertTrue(torch.equal(n, torch.nn.functional.interpolate(x, scale_factor=2)))
        self.assertEqual(metrics(n, y).sum().item(), 0.)
        converted = Scale2xUpscaler().upscale(self.image, 32, 32)
        ref = np.array(quantize_palette(converted, 256)).astype('float32') / 255.
        ref[:, :, :3] *= ref[:, :, 3:]
        np.testing.assert_allclose(self.data.scale[0].permute(1, 2, 0).numpy(), ref)

    def test_resume(self):
        config = configurations(True)['w8_nearest_detail']
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, goal in [('a', 1), ('a', 3), ('b', 3)]:
                train(root, name, config, self.data, self.data, goal, self.plan)
            a, b = [load(root / name / 'latest.pt') for name in ('a', 'b')]
            for key in a['model']:
                self.assertTrue(torch.equal(a['model'][key], b['model'][key]))
            self.assertEqual(len(a['history']), 3)

    def test_tournament_and_inference(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            winner, order = search(root, self.data, self.data, self.plan)
            self.assertEqual(search(root, self.data, self.data, self.plan), (winner, order))
            rounds = [read_json(root / f'round_{n}.json') for n in range(1, 5)]
            self.assertEqual([len(r) for r in rounds], [8, 4, 2, 3])
            self.assertEqual(len({(v['config']['base'], v['config']['detail'])
                                  for v in rounds[1].values()}), 4)
            for name, members in [(winner, [winner]), ('ensemble', [winner, 'replica']),
                                  ('specialists', ['block', 'item'])]:
                write_json(root / 'metrics.json', dict(run='unit', selected=name, members=members))
                for kind in ('block', 'item'):
                    output = upscale(root, self.image, kind, 'cpu')
                    self.assertEqual((output.size, output.mode), ((32, 32), 'RGBA'))


if __name__ == '__main__':
    unittest.main()
