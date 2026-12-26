"""Run the chosen V2 model from an unpacked results directory."""
import argparse
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from torch.nn import functional as F

from mc_upscale import scale2x_array
from sr_v2 import PixelV2, rgba, valid_rgba
from train_sr_v2 import load, read_json


@torch.no_grad()
def upscale(folder, image, kind, device):
    report = read_json(folder / 'metrics.json')
    if image.size != (16, 16):
        raise ValueError('Expected one 16x16 texture')
    array = np.array(image.convert('RGBA'))
    x = rgba([array], device)
    outputs = []
    names = [kind] if report['selected'] == 'specialists' else report['members']
    for name in names:
        if not name.isidentifier() or name not in report['members']:
            raise ValueError('Unexpected model name')
        saved = load(folder / name / 'best.pt')
        c = saved['config']
        if saved['run'] != report['run'] or c['kind'] not in ('all', kind):
            raise ValueError('Checkpoint mismatch')
        model = PixelV2(c['width'], c['depth'], c['base'] == 'direct').to(device)
        model.load_state_dict(saved['model'])
        model.eval()
        prior = (rgba([scale2x_array(array)], device) if c['base'] == 'scale'
                 else F.interpolate(x, scale_factor=2, mode='nearest'))
        outputs.append(valid_rgba(model(x, prior)))
    result = torch.stack(outputs).mean(0)[0]
    a = result[3:]
    rgb = result[:3] / a.clamp_min(1e-7)
    rgb = torch.where(a * 255 < .5, 0., rgb)
    pixels = torch.cat((rgb, a)).permute(1, 2, 0)
    return Image.fromarray((pixels.clamp(0, 1) * 255).round().byte().cpu().numpy())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('input', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--kind', required=True, choices=['block', 'item'])
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Choose a new output path')
    torch.set_num_threads(min(4, torch.get_num_threads()))
    with Image.open(args.input) as im:
        upscale(args.folder, im, args.kind, 'cpu').save(args.output, format='PNG')


if __name__ == '__main__':
    main()
