#!/usr/bin/env python3
"""Colab / 本地 2× 训练入口。默认仅用原创合成图跑 5 轮。
示例：python train_sr.py --stage train --epochs 100 --output runs
真实配对请同时提供 --lr-zip 与 --hr-zip，且仅使用有训练授权的数据。
检查点默认自动恢复。不同实验可使用不同 --output。
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import shutil
import time
import zipfile

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image
import torch
from torch import nn
import torch.nn.functional as F

SEED = 2026

def synthetic():
    # 只生成原创几何图案，每个基础图案生成两种配色。用于测速和验证流程。
    yy, xx = np.indices((32, 32))
    for i in range(240):
        rng = np.random.default_rng(SEED+i)
        field = rng.standard_normal((32, 32))
        for _ in range(2):
            field = (field*2 + np.roll(field,1,0) + np.roll(field,1,1))/4
        alpha = np.full(xx.shape, 255, np.uint8)
        if i%3 == 0:
            field += .28*np.cos(yy*2*np.pi/8 + .55*np.sin(xx*.4))
        elif i%3 == 1:
            field += .7*((yy+i)%8 == 0) - .35*((yy+i)%8 == 7)
        else:
            radius = rng.integers(8,15)
            alpha = np.uint8((xx-16)**2+(yy-16)**2 < radius**2)*255
        level = np.clip(np.rint(field*1.5),-3,3)
        for c in range(2):
            color = rng.integers(52,205,3)
            rgb = np.uint8(np.clip(color + level[...,None]*rng.integers(7,18,3),0,255))
            hr = np.dstack((rgb,alpha))
            lr = np.array(Image.fromarray(hr).resize((16,16),Image.Resampling.BOX))
            yield f'demo_{i:03}_{c}', str(i), lr, hr

def index_zip(z):
    result = {}
    for info in z.infolist():
        name = info.filename.replace(chr(92),'/')
        if not name.endswith('.png') or info.file_size > 2**20:
            continue
        if 'assets/' in name:
            name = 'assets/'+name.split('assets/',1)[1]
            if not re.match(r'assets/[^/]+/textures/(block|item)/',name):
                continue
        if name in result:
            raise ValueError('同名贴图，请移除重复版本目录：'+name)
        result[name] = info
    return result

def read_png(z, info, side):
    with Image.open(io.BytesIO(z.read(info))) as im:
        if im.size != (side,side):
            return None
        return np.array(im.convert('RGBA'))

def zip_pairs(low,high):
    colors = 'light_gray|light_blue|white|orange|magenta|yellow|lime|pink|gray|cyan|purple|blue|brown|green|red|black'
    with zipfile.ZipFile(low) as a, zipfile.ZipFile(high) as b:
        ia, ib = index_zip(a), index_zip(b)
        for name in sorted(ia.keys() & ib.keys()):
            x = read_png(a,ia[name],16)
            y = read_png(b,ib[name],32)
            if x is None or y is None or not x[...,3].any() or not y[...,3].any():
                continue
            group = re.sub(r'^(?:'+colors+r')_', '', Path(name).stem)
            group = re.sub(r'_?\d+$','',group)
            yield name, group, x, y

class Residual(nn.Module):
    def __init__(self,c):
        super().__init__()
        self.body = nn.Sequential(nn.Conv2d(c,c,3,padding=1),nn.SiLU(),nn.Conv2d(c,c,3,padding=1))
    def forward(self,x):
        return x + self.body(x)*.2

class PixelSR(nn.Module):
    def __init__(self):
        super().__init__()
        self.net = nn.Sequential(nn.Conv2d(4,32,3,padding=1),nn.SiLU(),
                                 *[Residual(32) for _ in range(4)],
                                 nn.Conv2d(32,16,3,padding=1),nn.PixelShuffle(2))
        nn.init.zeros_(self.net[-2].weight)
        nn.init.zeros_(self.net[-2].bias)
    def forward(self,x):
        return F.interpolate(x,scale_factor=2,mode='nearest') + self.net(x)

def valid_rgba(p):
    a=p[:,3:4].clamp(0,1)
    return torch.cat([torch.minimum(p[:,:3].clamp(0,1),a),a],1)

def objective(p,y):
    edge=sum(F.l1_loss(p.diff(dim=i),y.diff(dim=i)) for i in (2,3))
    return F.l1_loss(p,y)+.2*edge+.25*F.l1_loss(p[:,3:],y[:,3:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=["pilot", "train"], default="pilot")
    parser.add_argument("--epochs", type=int, default=100, help="训练总轮次，含 pilot")
    parser.add_argument("--batch", type=int, default=32)
    parser.add_argument("--output", type=Path, default=Path("mc_sr_runs"))
    parser.add_argument("--lr-zip", type=Path, help="获授权的 16× ZIP")
    parser.add_argument("--hr-zip", type=Path, help="配套并获授权的 32× ZIP")
    parser.add_argument("--require-gpu", action="store_true", help="无 CUDA 则退出")
    args = parser.parse_args()
    if (args.lr_zip is None) != (args.hr_zip is None):
        parser.error("两份 ZIP 应同时指定")
    if args.epochs < 1 or args.batch < 1:
        parser.error("轮次和批大小应为正整数")
    if args.require_gpu and not torch.cuda.is_available():
        parser.error("没有 CUDA GPU，请在 Colab 里切换到 GPU 运行时")
    DATA = 'demo' if args.lr_zip is None else 'paired_zip'
    RUN, TRAIN_EPOCHS, BATCH = args.stage, args.epochs, args.batch
    root = args.output.expanduser().resolve()
    print("训练模式", RUN, "数据", DATA, "PyTorch", torch.__version__)
    random.seed(SEED)
    np.random.seed(SEED)
    torch.manual_seed(SEED)
    DEVICE = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    if DEVICE.type == 'cuda':
        gpu = torch.cuda.get_device_properties(0)
        print(gpu.name, round(gpu.total_memory/2**30, 1), 'GiB')
        torch.cuda.reset_peak_memory_stats()
    else:
        torch.set_num_threads(min(4, torch.get_num_threads()))
        print('当前是 CPU。Colab 可在“运行时 → 更改运行时类型”选择 GPU。')
    pairs = (list(synthetic()) if DATA == 'demo'
             else list(zip_pairs(args.lr_zip, args.hr_zip)))

    # 相同的输入或目标只保留第一份，避免重复图跨集合。
    seen_lr, seen_hr, unique = set(),set(),[]
    for name,group,x,y in pairs:
        a,b = x.tobytes(),y.tobytes()
        if a in seen_lr or b in seen_hr:
            continue
        seen_lr.add(a)
        seen_hr.add(b)
        unique.append((name,group,x,y))
    groups = sorted(set(r[1] for r in unique))
    if len(groups)<5:
        raise ValueError('至少需要 5 个不同图案组，请检查文件路径、尺寸和去重结果。')
    random.Random(SEED).shuffle(groups)
    k = max(1,round(len(groups)*.15))
    valid_set, test_set = set(groups[:k]),set(groups[k:2*k])
    parts = {'train':[], 'val':[], 'test':[]}
    digest = hashlib.sha256(f'cnn-v1-{SEED}-{BATCH}'.encode())
    for name,group,x,y in unique:
        key = 'val' if group in valid_set else 'test' if group in test_set else 'train'
        parts[key].append((name,x,y))
        digest.update((key+name).encode()+x.tobytes()+y.tobytes())
    run_dir = root/(DATA+'-'+digest.hexdigest()[:16])
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir/'split.json').write_text(json.dumps({k:[x[0] for x in v] for k,v in parts.items()},ensure_ascii=False,indent=1))
    def tensor(rows,idx):
        z = torch.from_numpy(np.stack([r[idx] for r in rows])).float().permute(0,3,1,2)/255.
        z[:,:3] *= z[:,3:4]
        return z.contiguous()
    sets = {k:(tensor(v,1),tensor(v,2)) for k,v in parts.items()}
    print('去重后', {k:len(v) for k,v in parts.items()}, '目录',run_dir)

    @torch.no_grad()
    def assess(model,key):
        model.eval()
        x,y=sets[key]
        scores=[]
        for a,b in zip(x.split(BATCH),y.split(BATCH)):
            a,b=a.to(DEVICE),b.to(DEVICE)
            p=valid_rgba(model(a))
            nearest=F.interpolate(a,scale_factor=2,mode='nearest')
            scores.append(torch.stack([(v-b).abs().mean((1,2,3))*255 for v in (nearest,p)],1))
        return torch.cat(scores).cpu()

    def save_atomic(obj,dest):
        temp=dest.with_suffix('.tmp')
        torch.save(obj,temp)
        os.replace(temp,dest)

    def sync():
        if DEVICE.type=='cuda':
            torch.cuda.synchronize()

    torch.manual_seed(SEED)
    model=PixelSR().to(DEVICE)
    optimizer=torch.optim.AdamW(model.parameters(),lr=0.001,weight_decay=1e-4)
    checkpoint=run_dir/'latest.pt'
    best_file=run_dir/'best.pt'
    best=float('inf')
    start=stale=0
    history=[]
    goal=5 if RUN=='pilot' else TRAIN_EPOCHS
    if checkpoint.exists():
        state=torch.load(checkpoint,map_location='cpu',weights_only=True)
        model.load_state_dict(state['model'])
        optimizer.load_state_dict(state['optimizer'])
        start,stale,best,history=state['epoch'],state['stale'],state['best'],state['history']
        if not best_file.exists():
            raise FileNotFoundError('断点目录缺少 best.pt，请还原它或使用新的 --output 目录。')
        print('接续第',start,'轮')
    print('参数量',sum(p.numel() for p in model.parameters()))
    x,y=sets['train']
    for epoch in range(start+1,goal+1):
        if stale>=15:
            print('验证误差已连续 15 轮没有改善，停止。')
            break
        generator=torch.Generator().manual_seed(SEED+epoch)
        sync()
        t=time.perf_counter()
        model.train()
        total=torch.tensor(0.,device=DEVICE)
        for ids in torch.randperm(len(x),generator=generator).split(BATCH):
            a,b=x[ids].to(DEVICE),y[ids].to(DEVICE)
            optimizer.zero_grad(set_to_none=True)
            loss=objective(model(a),b)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(),1.)
            optimizer.step()
            total+=loss.detach()*len(ids)
        scores=assess(model,'val')
        sync()
        seconds=time.perf_counter()-t
        baseline,val=scores.mean(0).tolist()
        if not np.isfinite(val):
            raise ArithmeticError('误差异常，已停止，保留上个断点。')
        history.append([epoch,total.item()/len(x),baseline,val,seconds])
        improved=val<best
        if improved:
            best,stale=val,0
            save_atomic(dict(epoch=epoch,model=model.state_dict(),mae=val),best_file)
        else:
            stale+=1
        if improved or epoch%5==0 or epoch==goal or stale>=15:
            save_atomic(dict(epoch=epoch,model=model.state_dict(),optimizer=optimizer.state_dict(),
                             best=best,stale=stale,history=history),checkpoint)
        if epoch<=5 or epoch%5==0 or epoch==goal:
            print(f'第 {epoch} 轮  训练和验证 {seconds:.3f} 秒  验证 MAE {val:.3f}  最近邻 {baseline:.3f}')
    if history:
        speed=np.median([r[-1] for r in history[1:] or history])
        print(f'每轮中位数 {speed:.3f} 秒。按同样数据量跑 100 轮约 {speed*100/60:.2f} 分钟，未计入存盘时间。')
        if DEVICE.type=='cuda':
            print('峰值显存分配',round(torch.cuda.max_memory_allocated()/2**20,1),'MiB')
        (run_dir/'history.json').write_text(json.dumps(history))

    saved=torch.load(best_file,map_location='cpu',weights_only=True)
    model.load_state_dict(saved['model'])
    model.eval()
    key='val' if RUN=='pilot' else 'test'
    table=assess(model,key)
    print('最佳轮次',saved['epoch'],'评估集',key)
    print('最近邻、网络平均误差',table.mean(0).tolist(),'网络误差更小',int((table[:,1]<table[:,0]).sum()),'/',len(table))
    def rgba(t):
        a=t[3:4].clamp(0,1)
        return torch.cat([(t[:3]/a.clamp_min(1e-6)).clamp(0,1),a],dim=0).permute(1,2,0).numpy()
    xx,yy=sets[key]
    n=min(5,len(xx))
    with torch.no_grad():
        pp=valid_rgba(model(xx[:n].to(DEVICE))).cpu()
    fig,axes=plt.subplots(n,3,figsize=(8,n*2.55),squeeze=False)
    for i in range(n):
        for j,z in enumerate([xx[i],pp[i],yy[i]]):
            ax=axes[i,j]
            ax.set_facecolor('#424850')
            ax.imshow(rgba(z),interpolation='nearest')
            ax.set_xticks([])
            ax.set_yticks([])
            if not i:
                ax.set_title(['Nearest','CNN 2x','Target'][j])
        print(i+1,parts[key][i][0])
    plt.tight_layout()
    plt.savefig(run_dir/'preview.png',dpi=130)
    plt.close(fig)
    print('目录',run_dir)

    report = {
        "device": torch.cuda.get_device_name(0) if DEVICE.type == "cuda" else "CPU",
        "peak_allocated_mib": (torch.cuda.max_memory_allocated() / 2**20
                               if DEVICE.type == "cuda" else None),
        "source": DATA, "stage": RUN, "split_counts": {k:len(v) for k,v in parts.items()},
        "latest_epoch": history[-1][0], "best_epoch": saved["epoch"],
        "best_val_mae": saved["mae"], "epoch_median_seconds": float(speed),
        "evaluation": key, "nearest_mae": float(table[:,0].mean()),
        "cnn_mae": float(table[:,1].mean()),
        "improved_samples": int((table[:,1] < table[:,0]).sum()),
        "early_stop": stale >= 15,
    }
    (run_dir/"metrics.json").write_text(json.dumps(report, indent=2, ensure_ascii=False),
                                        encoding="utf-8")
    bundle = shutil.make_archive(str(run_dir), "zip", root_dir=run_dir)
    print("结果包", bundle)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
