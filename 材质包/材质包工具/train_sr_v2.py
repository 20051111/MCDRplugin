"""GPU-first, resumable multi-stage 2x texture experiments. See V2.md."""
import argparse
import copy
import csv
import hashlib
import json
import math
from pathlib import Path
import random
import time
import zipfile

import numpy as np
import torch

from sr_v2 import Data, PixelV2, metrics, objective, predict, split_pairs, summarize

KINDS = ('all', 'block', 'item')
FILES = ('train_sr_v2.py', 'sr_v2.py', 'train_sr.py', 'mc_upscale.py')


def write_json(path, obj):
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False), encoding='utf8')
    tmp.replace(path)


def read_json(path):
    return json.loads(path.read_text(encoding='utf8'))


def save(path, obj):
    tmp = path.with_suffix('.pt.tmp')
    torch.save(obj, tmp)
    tmp.replace(path)


def load(path):
    return torch.load(path, map_location='cpu', weights_only=True)


def configurations(smoke):
    configs = {}
    sizes = [(8, 1), (16, 2)] if smoke else [(64, 16), (80, 20)]
    for width, depth in sizes:
        for base, detail in [('nearest', False), ('nearest', True), ('scale', True), ('direct', True)]:
            name = f'w{width}_{base}_' + ('detail' if detail else 'l1')
            configs[name] = dict(width=width, depth=depth, base=base, detail=detail,
                                 seed=2026, kind='all')
    return configs


def create(config, device):
    torch.manual_seed(config['seed'])
    net = PixelV2(config['width'], config['depth'], config['base'] == 'direct').to(
        device=device, memory_format=torch.channels_last)
    opt = torch.optim.AdamW(net.parameters(), lr=.0003, weight_decay=.0001,
                            fused=device.type == 'cuda')
    scaler = torch.amp.GradScaler('cuda', enabled=device.type == 'cuda', init_scale=2048)
    return net, opt, scaler


def update(bundle, tensors, detail):
    net, opt, scaler = bundle
    x, prior, y = tensors
    opt.zero_grad(set_to_none=True)
    with torch.autocast('cuda', enabled=scaler.is_enabled()):
        raw = net(x, prior)
    loss = objective(raw, y, detail)
    scaler.scale(loss).backward()
    scaler.unscale_(opt)
    torch.nn.utils.clip_grad_norm_(net.parameters(), 1.)
    scaler.step(opt)
    scaler.update()
    return loss.detach()


def sync(device):
    if device.type == 'cuda':
        torch.cuda.synchronize(device)


def benchmark(data, config, size):
    device = data.x.device
    bundle = create(config, device)
    g = torch.Generator(device=device).manual_seed(100)
    ids = torch.arange(size, device=device) % len(data.names)
    torch.cuda.reset_peak_memory_stats()
    for i in range(7):
        if i == 2:
            sync(device)
            start = time.perf_counter()
        loss = update(bundle, data.batch(ids, config['base'], g), True)
    sync(device)
    elapsed = time.perf_counter() - start
    if not torch.isfinite(loss):
        raise ArithmeticError('Non-finite loss during calibration')
    return dict(batch=size, samples_sec=5 * size / elapsed,
                peak_mib=torch.cuda.max_memory_allocated() / 2**20)


def choose_batch(data, config):
    results = []
    for size in (32, 64, 128, 256):
        try:
            row = benchmark(data, config, size)
            print('GPU calibration', row)
            results.append(row)
        except torch.cuda.OutOfMemoryError:
            print('Out of memory at', size)
            break
    torch.cuda.empty_cache()
    if not results:
        raise RuntimeError('Insufficient GPU memory even at batch 32')
    # Keep more optimization steps if a smaller batch is within 5% of peak speed.
    threshold = .95 * max(r['samples_sec'] for r in results)
    return next(r['batch'] for r in results if r['samples_sec'] >= threshold), results


def epoch_lr(epoch, total):
    warm = min(8, total // 5)
    if epoch <= warm:
        return .0003 * epoch / warm
    return .00002 + .00028 * (.5 + .5 * math.cos(math.pi * (epoch - warm) / (total - warm)))


def train(root, name, config, train_set, val_set, goal, plan):
    folder = root / name
    folder.mkdir(exist_ok=True)
    latest = folder / 'latest.pt'
    best_path = folder / 'best.pt'
    device = train_set.x.device
    batch = plan['batch']
    bundle = create(config, device)
    net, opt, scaler = bundle
    ids = train_set.indices(config['kind'])
    val_ids = val_set.indices(config['kind'])
    history, best, best_state = [], None, None
    if latest.exists():
        state = load(latest)
        if state['config'] != config or state['run'] != plan['run']:
            raise ValueError(f'Incompatible checkpoint: {latest}')
        net.load_state_dict(state['model'])
        opt.load_state_dict(state['optimizer'])
        scaler.load_state_dict(state['scaler'])
        history, best, best_state = state['history'], state['best'], state['best_state']
        del state
    if device.type == 'cuda':
        torch.cuda.reset_peak_memory_stats()
    start = len(history)
    print(f'[{name}] {start} -> {goal}  train={len(ids)}  val={len(val_ids)}  batch={batch}')
    for epoch in range(start + 1, goal + 1):
        if best and (epoch - 1 - best['epoch']) >= plan['patience']:
            break
        epoch_start = time.perf_counter()
        net.train()
        lr = epoch_lr(epoch, plan['goals'][-1])
        for group in opt.param_groups:
            group['lr'] = lr
        gen = torch.Generator(device=device).manual_seed(config['seed'] * 10000 + epoch)
        pool = ids.repeat(plan['views'])
        order = pool[torch.randperm(len(pool), generator=gen, device=device)]
        total = torch.zeros((), device=device)
        for subset in order.split(batch):
            tensors = train_set.batch(subset, config['base'], gen)
            total += update(bundle, tensors, config['detail']) * len(subset)
        pred = predict(net, val_set, val_ids, config['base'], batch, scaler.is_enabled())
        row = summarize(metrics(pred, val_set.y[val_ids]))
        loss = total.item() / len(pool)
        if not math.isfinite(loss + row['score']):
            raise ArithmeticError(f'{name} epoch {epoch}: non-finite values, last checkpoint kept')
        seconds = time.perf_counter() - epoch_start
        row.update(epoch=epoch, loss=loss, seconds=seconds, lr=lr,
                   peak_mib=torch.cuda.max_memory_allocated() / 2**20 if scaler.is_enabled() else None)
        history.append(row)
        if best is None or row['score'] < best['score']:
            best = row
            best_state = copy.deepcopy(net.state_dict())
        stopped = epoch - best['epoch'] >= plan['patience']
        if epoch % 5 == 0 or epoch == goal or stopped or epoch == 1:
            # Store current + best in the same atomic checkpoint to survive interruptions.
            save(latest, dict(run=plan['run'], config=config, history=history, best=best,
                              best_state=best_state, model=net.state_dict(),
                              optimizer=opt.state_dict(), scaler=scaler.state_dict()))
            write_json(folder / 'history.json', history)
            print(f"  {epoch} loss={loss:.5f} MAE={row['mae']:.4f} score={row['score']:.4f}"
                  f" best={best['epoch']} time={seconds:.3f}s", flush=True)
        if stopped:
            break
    if best is None:
        raise RuntimeError('No valid validation epoch')
    save(best_path, dict(config=config, model=best_state, run=plan['run'], validation=best))
    write_json(folder / 'history.json', history)
    summary = dict(name=name, config=config, params=sum(t.numel() for t in net.parameters()),
                   epochs=len(history), best=best, stopped=len(history)-best['epoch'] >= plan['patience'],
                   median_sec=float(np.median([h['seconds'] for h in history])),
                   peak_mib=max(h['peak_mib'] or 0 for h in history) or None)
    write_json(folder / 'result.json', summary)
    return summary


def run_round(root, stage, configs, goal, train_set, val_set, plan):
    path = root / f'round_{stage}.json'
    # A completed round is immutable. Never re-rank round 1 with later checkpoints.
    if path.exists():
        return read_json(path)
    rows = {}
    for name, config in configs.items():
        rows[name] = train(root, name, config, train_set, val_set, goal, plan)
    write_json(path, rows)
    return rows


def search(root, train_set, val_set, plan):
    configs = configurations(plan['smoke'])
    for stage, (goal, keep) in enumerate(zip(plan['goals'], (4, 2, 1)), 1):
        results = run_round(root, stage, configs, goal, train_set, val_set, plan)
        order = sorted(results, key=lambda n: results[n]['best']['score'])
        print('Round', stage, 'validation order:', order)
        if stage == 1:
            # Direct prediction starts much farther from a sensible image.
            # Keep the better width within each of the four methods for round 2.
            promoted = {}
            for name in order:
                cfg = configs[name]
                promoted.setdefault((cfg['base'], cfg['detail']), name)
            configs = {k: configs[k] for k in promoted.values()}
        else:
            configs = {k: configs[k] for k in order[:keep]}
    winner, config = next(iter(configs.items()))
    extra = {'replica': dict(config, seed=2027),
             'block': dict(config, kind='block'), 'item': dict(config, kind='item')}
    run_round(root, 4, extra, plan['goals'][-1], train_set, val_set, plan)
    return winner, order


@torch.no_grad()
def infer(root, name, data, plan, kind='all'):
    saved = load(root / name / 'best.pt')
    c = saved['config']
    if c['kind'] != kind or saved['run'] != plan['run']:
        raise ValueError(f'Wrong model: {name}')
    model = PixelV2(c['width'], c['depth'], c['base'] == 'direct').to(device=data.x.device,
                                               memory_format=torch.channels_last)
    model.load_state_dict(saved['model'])
    return predict(model, data, data.indices(kind), c['base'], plan['batch'], plan['amp'])


def candidates(root, data, plan, winner, order):
    predictions = {name: infer(root, name, data, plan) for name in order}
    predictions['replica'] = infer(root, 'replica', data, plan)
    predictions['ensemble'] = .5 * (predictions[winner] + predictions['replica'])
    pair = torch.empty_like(data.y)
    for kind in ('block', 'item'):
        pair[data.indices(kind)] = infer(root, kind, data, plan, kind)
    predictions['specialists'] = pair
    return predictions


def breakdown(pred, data):
    values = metrics(pred, data.y)
    return {kind: summarize(values[data.indices(kind)]) for kind in KINDS}


def choose(root, val, plan, winner, order):
    path = root / 'selection.json'
    if path.exists():
        return read_json(path)
    predictions = candidates(root, val, plan, winner, order)
    scores = {key: breakdown(p, val) for key, p in predictions.items()}
    selected = min(scores, key=lambda name: scores[name]['all']['score'])
    scores.update(nearest=breakdown(val.nearest, val), scale=breakdown(val.scale, val))
    choice = dict(winner=winner, finalists=order, selected=selected, validation=scores)
    write_json(path, choice)
    return choice


def preview(root, data, pred, delta):
    import matplotlib.pyplot as plt
    rng = random.Random(2026)
    for group in ('block', 'item'):
        ids = data.indices(group).tolist()
        ordered = sorted(ids, key=lambda i: delta[i], reverse=True)
        picks = [('random', i) for i in rng.sample(ids, min(3, len(ids)))]
        picks += [('top', i) for i in ordered[:2]] + [('bottom', i) for i in ordered[-2:]]
        fig, axes = plt.subplots(len(picks), 5, figsize=(12, 2 * len(picks)), layout='constrained')
        for row, (label, i) in enumerate(picks):
            tensors = (data.nearest[i], data.scale[i], pred[i], data.y[i])
            for col, t in enumerate(tensors):
                ax = axes[row, col]
                rgb = (t[:3] + .24 * (1-t[3:])).clamp(0, 1)
                ax.imshow(rgb.permute(1, 2, 0).cpu().numpy(), interpolation='nearest')
            diff = (pred[i] - data.nearest[i]).abs().mean(0).cpu().numpy() * 10
            axes[row, 4].imshow(diff, interpolation='nearest', cmap='magma', vmin=0, vmax=1)
            name = Path(data.names[i]).stem
            axes[row, 0].set_ylabel(f'{label}\n{name}\nMAE gain {delta[i]:+.3f}',
                                    rotation=0, ha='right', va='center', fontsize=8)
            for ax in axes[row]:
                ax.set_xticks([])
                ax.set_yticks([])
        for ax, title in zip(axes[0], ['Nearest', 'Scale2x', 'V2', 'Target', '|V2 - Nearest| x10']):
            ax.set_title(title)
        fig.savefig(root / f'{group}.png', dpi=125)
        plt.close(fig)


def curves(root, choice):
    import matplotlib.pyplot as plt
    fig, axes = plt.subplots(2, 1, figsize=(11, 8), layout='constrained')
    for ax, key in zip(axes, ['score', 'mae']):
        for name in read_json(root / 'round_1.json'):
            history = read_json(root / name / 'history.json')
            ax.plot([r['epoch'] for r in history], [r[key] for r in history], label=name)
        for method in ('nearest', 'scale'):
            ax.axhline(choice['validation'][method]['all'][key], ls='--',
                       color='black' if method == 'nearest' else 'gray', label=method)
        ax.set_xlabel('Epoch')
        ax.set_ylabel('Validation ' + key)
        ax.legend(loc='upper left', bbox_to_anchor=(1, 1), fontsize=8)
    fig.savefig(root / 'curves.png', dpi=120)
    plt.close(fig)


def evaluate(root, test, plan, choice):
    # Selection is already frozen. No test feedback goes into the tournament.
    selected = choice['selected']
    winner = choice['winner']
    if selected == 'specialists':
        pred = torch.empty_like(test.y)
        for kind in ('block', 'item'):
            pred[test.indices(kind)] = infer(root, kind, test, plan, kind)
        members = ['block', 'item']
    elif selected == 'ensemble':
        members = [winner, 'replica']
        pred = sum(infer(root, name, test, plan) for name in members) * .5
    else:
        members = [selected]
        pred = infer(root, selected, test, plan)
    predictions = dict(nearest=test.nearest, scale=test.scale, v2=pred)
    scores = {k: metrics(p, test.y) for k, p in predictions.items()}
    masks = {k: ((p[:, 3] >= .5) != (test.y[:, 3] >= .5)).sum((1, 2))
             for k, p in predictions.items()}
    results = {}
    for kind in KINDS:
        ids = test.indices(kind)
        row = dict(count=len(ids))
        for name, values in scores.items():
            row[name] = summarize(values[ids])
            row[name]['mask_errors_per_image'] = masks[name][ids].float().mean().item()
        for base in ('nearest', 'scale'):
            gain = scores[base][ids, 0] - scores['v2'][ids, 0]
            row['vs_' + base] = dict(mae_gain=gain.mean().item(),
                                    improved=int((gain > 0).sum()), worse=int((gain < 0).sum()))
        results[kind] = row
    with (root / 'samples.csv').open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['path', 'nearest_mae', 'scale_mae', 'v2_mae', 'nearest_mask_errors',
                         'scale_mask_errors', 'v2_mask_errors'])
        columns = [s[:, 0].tolist() for s in scores.values()] + [s.tolist() for s in masks.values()]
        writer.writerows(zip(test.names, *columns))
    report = dict(run=plan['run'], smoke=plan['smoke'], source='paired_zip', evaluation='test',
                  selected=selected, members=members, results=results)
    preview(root, test, pred, (scores['nearest'][:, 0] - scores['v2'][:, 0]).tolist())
    curves(root, choice)
    write_json(root / 'metrics.json', report)
    print(json.dumps(report, indent=2))
    return members


def package(root, members):
    # Keep every resumable state on disk, share only the winning inference weights.
    archive = root.parent / (root.name + '.zip')
    tmp = archive.with_suffix('.zip.tmp')
    with zipfile.ZipFile(tmp, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        for path in sorted(root.rglob('*')):
            if (path.suffix in ('.png', '.json', '.csv') and path.name != 'progress.json') or (
                    path.name == 'best.pt' and path.parent.name in members):
                z.write(path, path.relative_to(root))
        for name in FILES + ('predict_sr_v2.py',):
            z.write(Path(__file__).with_name(name), 'code/' + name)
    tmp.replace(archive)
    print('RESULT', archive)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lr-zip', required=True, type=Path)
    parser.add_argument('--hr-zip', required=True, type=Path)
    parser.add_argument('--output', type=Path, default=Path('sr_runs'))
    parser.add_argument('--batch', type=int, default=0, help='0 benchmarks 32,64,128,256 on GPU')
    parser.add_argument('--views', type=int, default=4, help='randomly augmented views per image per epoch')
    parser.add_argument('--goals', nargs=3, type=int, default=[40, 160, 500])
    parser.add_argument('--patience', type=int, default=45)
    parser.add_argument('--expect-id', help='V1 split fingerprint prefix')
    parser.add_argument('--smoke', action='store_true', help='tiny models and data, never use as quality evidence')
    parser.add_argument('--require-gpu', action='store_true')
    args = parser.parse_args()
    a, b, c = args.goals
    if not 0 < a < b < c or args.batch < 0 or args.views < 1 or args.patience < 1:
        parser.error('Need increasing positive goals, positive patience and views, batch >= 0')
    return args


def main():
    args = arguments()
    gpu = torch.cuda.is_available()
    if args.require_gpu and not gpu:
        raise RuntimeError('CUDA unavailable. Select a GPU runtime before training.')
    device = torch.device('cuda' if gpu else 'cpu')
    if not gpu:
        torch.set_num_threads(min(4, torch.get_num_threads()))
    parts, fingerprint = split_pairs(args.lr_zip, args.hr_zip)
    if args.expect_id and not fingerprint.startswith(args.expect_id):
        raise ValueError('Data fingerprint mismatch: ' + fingerprint)
    if args.smoke:
        args.views, args.goals, args.batch = 1, [1, 2, 3], 8
        for key, rows in parts.items():
            parts[key] = [r for kind in ('block', 'item')
                          for r in [v for v in rows if '/textures/' + kind + '/' in v[0]][:8]]
    plan = dict(fingerprint=fingerprint, smoke=args.smoke, views=args.views, goals=args.goals,
                patience=args.patience, requested_batch=args.batch, amp=gpu,
                device=torch.cuda.get_device_name() if gpu else 'CPU',
                torch=str(torch.__version__), source='paired_zip',
                split_counts={k: len(v) for k, v in parts.items()},
                files={n: hashlib.sha256(Path(__file__).with_name(n).read_bytes()).hexdigest()
                       for n in FILES})
    key = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:16]
    root = args.output.resolve() / (('smoke-' if args.smoke else 'v2-') + key)
    root.mkdir(exist_ok=True, parents=True)
    print(plan['device'], plan['split_counts'], 'dataset', fingerprint, 'directory', root)
    train_set = Data(parts['train'], device)
    val = Data(parts['val'], device)
    if (root / 'plan.json').exists():
        plan = read_json(root / 'plan.json')
    else:
        batch, timings = args.batch or 32, []
        if gpu and not args.batch:
            batch, timings = choose_batch(train_set, configurations(False)['w80_scale_detail'])
        plan.update(run=key, batch=batch, calibration=timings)
        write_json(root / 'plan.json', plan)
    write_json(root / 'progress.json', dict(run=key, directory=str(root), status='training'))
    print('Using batch', plan['batch'], 'views', plan['views'], 'AMP', plan['amp'])
    write_json(root / 'split.json', {k: [r[0] for r in v] for k, v in parts.items()})
    winner, finalists = search(root, train_set, val, plan)
    choice = choose(root, val, plan, winner, finalists)
    print('Locked validation selection:', choice['selected'])
    if not (root / 'metrics.json').exists():
        members = evaluate(root, Data(parts['test'], device), plan, choice)
    else:
        members = read_json(root / 'metrics.json')['members']
    package(root, members)
    write_json(root / 'progress.json', dict(run=key, directory=str(root), status='complete'))


if __name__ == '__main__':
    main()
