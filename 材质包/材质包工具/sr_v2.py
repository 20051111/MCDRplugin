"""2x RGBA models, paired data and evaluation shared by the V2 experiments."""
import hashlib
import random
import re
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from mc_upscale import scale2x_array
from train_sr import SEED, valid_rgba, zip_pairs

# Restrict 90-degree rotations to surface patterns without a defined up axis.
ROTATABLE = re.compile(r'^(stone|dirt|sand|gravel|granite|andesite|diorite|'
                       r'cobblestone|netherrack|end_stone|.*_wool|.*_concrete|'
                       r'.*_concrete_powder|.*_terracotta|.*_ore)$')
METRICS = ('mae', 'alpha', 'edge', 'texture', 'score')


def split_pairs(low, high):
    """Match the V1 deduplication order and group partition, regardless of GPU batch."""
    seen_x, seen_y, rows = set(), set(), []
    for name, group, x, y in zip_pairs(low, high):
        if '/textures/block/' not in name and '/textures/item/' not in name:
            continue
        a, b = x.tobytes(), y.tobytes()
        if a not in seen_x and b not in seen_y:
            seen_x.add(a)
            seen_y.add(b)
            rows.append((name, group, x, y))
    groups = sorted({row[1] for row in rows})
    if len(groups) < 5:
        raise ValueError('Too few distinct texture groups')
    random.Random(SEED).shuffle(groups)
    k = max(1, round(len(groups) * .15))
    val, test = set(groups[:k]), set(groups[k:2*k])
    parts = dict(train=[], val=[], test=[])
    fingerprint = hashlib.sha256(f'cnn-v1-{SEED}-32'.encode())
    for name, group, x, y in rows:
        key = 'val' if group in val else 'test' if group in test else 'train'
        parts[key].append((name, x, y))
        fingerprint.update((key + name).encode() + x.tobytes() + y.tobytes())
    for key, part in parts.items():
        for kind in ('block', 'item'):
            if not any('/textures/' + kind + '/' in r[0] for r in part):
                raise ValueError(f'{key} has no {kind} samples')
    return parts, fingerprint.hexdigest()


def rgba(arrays, device):
    t = torch.from_numpy(np.stack(arrays)).to(device=device, dtype=torch.float32)
    t = t.permute(0, 3, 1, 2) / 255
    t[:, :3] *= t[:, 3:]
    return t


class Data:
    """Store all small tensors on the training device. No PIL calls per batch."""
    def __init__(self, rows, device):
        self.names = [r[0] for r in rows]
        self.x = rgba([r[1] for r in rows], device)
        self.y = rgba([r[2] for r in rows], device)
        # For a 16x16 input Scale2x cannot introduce more than 256 colours.
        # Thus the converter's default 256-colour postfilter is an identity.
        self.scale = rgba([scale2x_array(r[1]) for r in rows], device)
        self.nearest = F.interpolate(self.x, scale_factor=2, mode='nearest')
        self.item = torch.tensor(['/textures/item/' in n for n in self.names], device=device)
        self.rotate = torch.tensor([
            '/textures/block/' in n and 'glazed' not in n and bool(ROTATABLE.fullmatch(Path(n).stem))
            for n in self.names], device=device)

    def indices(self, kind):
        if kind == 'all':
            return torch.arange(len(self.names), device=self.x.device)
        return torch.where(self.item if kind == 'item' else ~self.item)[0]

    def batch(self, ids, base, generator=None):
        tensors = self.x[ids], (self.scale if base == 'scale' else self.nearest)[ids], self.y[ids]
        if generator is None:
            return tensors
        bits = torch.rand((3, len(ids), 1, 1, 1), device=ids.device, generator=generator) < .5
        rotate = self.rotate[ids, None, None, None]

        def transform(t):
            t = torch.where(bits[0], t.flip(3), t)
            t = torch.where(bits[1] & rotate, t.flip(2), t)
            return torch.where(bits[2] & rotate, t.transpose(2, 3), t)
        return tuple(transform(t) for t in tensors)


class Block(nn.Module):
    def __init__(self, width):
        super().__init__()
        self.branch = nn.Sequential(nn.Conv2d(width, width, 3, padding=1),
                                    nn.SiLU(), nn.Conv2d(width, width, 3, padding=1))

    def forward(self, x):
        return x + .2 * self.branch(x)


class PixelV2(nn.Module):
    """Predict four subpixels per site using the LR image, its detail and a 2x prior."""
    def __init__(self, width, depth, direct=False):
        super().__init__()
        self.direct = direct
        self.head = nn.Conv2d(24, width, 3, padding=1)
        self.blocks = nn.Sequential(*(Block(width) for _ in range(depth)))
        self.tail = nn.Conv2d(width, 16, 3, padding=1)
        nn.init.normal_(self.tail.weight, 0., .001)
        nn.init.zeros_(self.tail.bias)

    def forward(self, x, prior):
        detail = x - F.avg_pool2d(x, 3, 1, 1, count_include_pad=False)
        features = torch.cat((x, detail * 3, F.pixel_unshuffle(prior, 2)), 1)
        h = self.head(features.contiguous(memory_format=torch.channels_last))
        output = F.pixel_shuffle(self.tail(self.blocks(h)), 2).float()
        return output if self.direct else prior + output


def mean_abs(t):
    return t.abs().mean((1, 2, 3))


def local_contrast(t, size):
    # Mean absolute deviation in each non-overlapping patch.
    center = F.avg_pool2d(t, size)
    return F.avg_pool2d((t - F.interpolate(center, scale_factor=size)).abs(), size)


def components(p, y):
    error = p - y
    edge = (mean_abs(error.diff(dim=2)) + mean_abs(error.diff(dim=3))) / 2
    texture = sum(mean_abs(local_contrast(p, s) - local_contrast(y, s))
                  for s in (2, 4)) / 2
    return mean_abs(error), mean_abs(error[:, 3:]), edge, texture


def objective(raw, y, detail):
    if not detail:
        return (raw - y).abs().mean()
    # Smooth small deviations around the repeated LR colours. Keep gradients for
    # out-of-gamut predictions by supervising the raw residual before clipping.
    pixel = F.smooth_l1_loss(raw, y, beta=.04)
    _, alpha, edge, texture = components(raw, y)
    # Soft Dice gives a small object as much say as an opaque block in shape loss.
    mask, target = raw[:, 3].clamp(0, 1), y[:, 3]
    overlap = (mask * target).sum((1, 2))
    dice = 1 - (2 * overlap + 1) / ((mask.square() + target.square()).sum((1, 2)) + 1)
    return pixel + (.20 * alpha + .25 * edge + .30 * texture + .08 * dice).mean()


def metrics(p, y):
    mae, alpha, edge, texture = components(p, y)
    score = mae + .10 * alpha + .25 * edge + .20 * texture
    return torch.stack((mae, alpha, edge, texture, score), 1) * 255


def summarize(values):
    return dict(zip(METRICS, values.mean(0).tolist()))


@torch.no_grad()
def predict(net, data, ids, base, batch, amp):
    net.eval()
    result = []
    for indices in ids.split(batch):
        x, prior, _ = data.batch(indices, base)
        with torch.autocast('cuda', enabled=amp):
            result.append(valid_rgba(net(x, prior)))
    return torch.cat(result)
