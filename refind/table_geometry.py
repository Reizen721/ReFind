"""Measurements in cm, board drive time in seconds. All poses are estimates."""
from heapq import heappop, heappush
import math
from statistics import median


def fit_drive(report):
    samples = report["samples"]
    if report["reason"] != "ok" or not 1980 <= report["drive_ms"] <= 2050:
        raise ValueError("未完成两秒测速，请查看实际时长和停车原因。若触发 15 cm 门槛，请将反射物放远后重测。")
    if len(samples) != 11 or not 0 <= samples[0][0] <= 30:
        raise ValueError("需要起点和十次独立测距，请重测")
    baseline = samples[0][1]
    for i, (ms, mm) in enumerate(samples):
        if abs(ms - 200 * i) > 65 or not 20 <= mm <= 4000:
            raise ValueError("两秒内的采样有缺失、迟到或无回波，请重测")
    times = [min(ms, report["drive_ms"]) / 1000 for ms, _ in samples]
    travel = [(baseline - mm) / 10 for _, mm in samples]
    dt = [b-a for a,b in zip(times,times[1:])]
    rates = [(b-a)/delta for a,b,delta in zip(travel,travel[1:],dt)]
    if min(rates) < -1 or travel[-1] < 1.5:
        raise ValueError("测距出现回跳或总位移不足，请固定反射物后重测")
    # A 1 mm sonar count is about 0.5 cm/s at 5 Hz. Compare both
    # adjacent rates and end-to-end drift, so a slow ramp is not a plateau.
    windows = []
    for first in range(len(rates)):
        for end in range(first+3, len(rates)+1):
            segment = rates[first:end]
            speed = median(segment)
            if not 0.5 <= speed <= 150:
                continue
            tol = max(.55, speed*.12)
            if (max(abs(v-speed) for v in segment) > tol
                    or abs(segment[-1]-segment[0]) > tol
                    or any(abs(a-b) > tol+.05 for a,b in zip(segment,segment[1:]))):
                continue
            windows.append((end-first, speed, first, end))
    if not windows:
        raise ValueError("未检测到持续三个采样区间的匀速段，请对准固定反射物重测")
    peak = max(w[1] for w in windows)
    _, _, first, end = max(w for w in windows if w[1] >= peak-max(.55,peak*.12))
    tx, ty = times[first:end+1], travel[first:end+1]
    mx, my = sum(tx)/len(tx), sum(ty)/len(ty)
    speed = sum((x-mx)*(y-my) for x,y in zip(tx,ty))/sum((x-mx)**2 for x in tx)
    lag = max(0, mx-my/speed)
    rms = math.sqrt(sum(((x-mx)*speed+my-y)**2 for x,y in zip(tx,ty))/len(tx))
    if max(rates) > max(peak*1.8, peak+3):
        raise ValueError("测距离群或高速段过短，无法可靠辨认巡航速度，请重测")
    # Pool adjacent decreasing measurements so the interpolated cumulative travel
    # is monotone even when the initial stationary readings fluctuate.
    blocks = []
    for distance in travel:
        blocks.append((max(0., distance), 1))
        while len(blocks) > 1 and blocks[-2][0]/blocks[-2][1] > blocks[-1][0]/blocks[-1][1]:
            total, count = blocks.pop()
            prior, n = blocks.pop()
            blocks.append((prior + total, n + count))
    curve = [value/n for value,n in blocks for _ in range(n)]
    return {"curve": [[t, cm] for t,cm in zip(times,curve)],
            "speed_cm_s": speed, "startup_s": lag, "rms_cm": rms,
            "steady_ms": [samples[first][0],samples[end][0]], "interval_cm_s": rates,
            "drive_ms": report["drive_ms"], "samples": samples, "distance_cm": travel[-1]}


def displacement(fit, milliseconds):
    t = milliseconds / 1000
    curve = fit.get("curve", [])
    for (a,da),(b,db) in zip(curve,curve[1:]):
        if t <= b and b > a:
            return da + (db-da)*max(0, t-a)/(b-a)
    if curve:
        return curve[-1][1] + max(0, t-curve[-1][0])*fit["speed_cm_s"]
    return fit["speed_cm_s"] * max(0, t - fit["startup_s"])


def duration_for_distance(fit, cm):
    """Longest drive in whole milliseconds that fits the remaining distance."""
    low, high = 0, 2024
    while low < high:
        mid = (low+high+1)//2
        if displacement(fit, mid) <= cm:
            low = mid
        else:
            high = mid-1
    return low


def rectangle(edges, turns, inset, *, wheel_path=False):
    # Closing the fourth edge at the starting mark needs only three turns.
    if len(edges) != 4 or len(turns) != (3 if wheel_path else 4) or min(turns) <= 0:
        raise ValueError("需要四条完整边和相邻边之间的转向记录")
    a,b,c,d = [x["cm"] for x in edges]
    error = math.hypot(a-c, b-d)
    if not all(math.isfinite(v) and v>0 for v in (a,b,c,d)):
        raise ValueError("有一条边缺少有效位移，无法计算矩形尺寸")
    imbalance = max(abs(a-c)/max(a,c), abs(b-d)/max(b,d))
    turn = median(turns)
    spread = max(abs(t/turn-1) for t in turns)
    return {"length_cm": (a+c)/2+2*inset, "width_cm": (b+d)/2+2*inset, "inset_cm": inset,
            "closure_error_cm": error, "edges": edges, "turns_ms": turns, "quarter_ms": turn,
            "opposite_error":imbalance, "turn_spread":spread,
            "size_reserve_cm":max(abs(a-c),abs(b-d))/2,
            "origin_confirmed": True}


def snake_route(rect,swath,clearance):
    """Fixed rows across the first taught side. Y increases only on connectors."""
    pad = rect["inset_cm"] + max(7.65,clearance) + 2.5 + rect.get("size_reserve_cm",0)
    length,width=rect["length_cm"],rect["width_cm"]
    if min(length,width)<=2*pad+.5:
        raise ValueError("这张地图扣除轮组及转身余量后太窄，无法走蛇形路线")
    left,right=pad,length-pad
    bottom,top=pad,width-pad
    count=max(2,math.ceil((top-bottom)/(.8*swath))+1)
    if count>200:
        raise ValueError("本桌路线超过 200 行，请核对地图与视野")
    vertices=[[left,bottom]]
    legs=[]
    for row in range(count):
        y=bottom+(top-bottom)*row/(count-1)
        end=right if row%2==0 else left
        if row:
            connector=[vertices[-1][0],y]
            legs.append(dict(start=vertices[-1],end=connector,kind="connector",row=row+1,heading=90))
            vertices.append(connector)
        dest=[end,y]
        legs.append(dict(start=vertices[-1],end=dest,kind="row",row=row+1,heading=0 if row%2==0 else 180))
        vertices.append(dest)
    return dict(strategy="snake",vertices=vertices,legs=legs,rows=count,drive_inset_cm=pad,
                points=[dict(x=l["end"][0],y=l["end"][1],heading=l["heading"]) for l in legs])


def checkpoints(rect, swath, near, far):
    """Cover each cell by a conservative inscribed rectangle in the camera footprint."""
    length, width, inset = (rect[k] for k in ("length_cm","width_cm","inset_cm"))
    if not 0 < swath <= 500 or not 0 <= near < far <= 500:
        raise ValueError("请输入实测可识别视野的宽度、近端和远端")
    nx, ny = math.ceil(length / ((far-near)*.8)), math.ceil(width/(swath*.8))
    # Split the center seam: the two outer ends may require opposing views.
    nx += nx % 2
    if nx*ny > 2000:
        raise ValueError("视野过小或地图过大，覆盖点超过 2000")
    points = []
    for j in range(ny):
        lo_y, hi_y = width*j/ny, width*(j+1)/ny
        lower, upper = max(inset, hi_y-swath/2), min(width-inset, lo_y+swath/2)
        if lower > upper + 1e-8:
            raise ValueError("实测视野无法从安全内缩线覆盖桌边，需要调整相机视野")
        y = (lower+upper)/2
        sign = 1 if j%2 == 0 else -1
        for i in (range(nx) if sign==1 else reversed(range(nx))):
            lo, hi = length*i/nx, length*(i+1)/nx
            for facing in (sign, -sign):
                xmin, xmax = (hi-far, lo-near) if facing==1 else (hi+near, lo+far)
                left, right = max(inset,xmin), min(length-inset,xmax)
                if left <= right + 1e-8:
                    points.append({"x": (left+right)/2, "y": y, "heading": 0 if facing==1 else 180,
                                   "cell": [lo,lo_y,hi,hi_y]})
                    break
            else:
                raise ValueError("有区域位于相机盲区，当前内缩距离和实测视野无法覆盖全桌")
    return points


def clear(a,b,obstacles):
    dx,dy = b[0]-a[0], b[1]-a[1]
    length2=dx*dx+dy*dy
    for x,y,r in obstacles:
        t = max(0,min(1,((x-a[0])*dx+(y-a[1])*dy)/length2)) if length2 else 0
        if math.hypot(a[0]+t*dx-x,a[1]+t*dy-y) <= r:
            return False
    return True


def route(a,b,rect,obstacles):
    """Shortest collision-free grid path to the original waypoint inside the taught bounds."""
    pad=rect["inset_cm"]
    limit_x,limit_y=rect["length_cm"]-pad,rect["width_cm"]-pad
    if any(not (pad-.01 <= x <= limit_x+.01 and pad-.01 <= y <= limit_y+.01) for x,y in (a,b)):
        return None
    if clear(a,b,obstacles): return [b]
    if not clear(a,a,obstacles) or not clear(b,b,obstacles): return None
    step=max(3, (limit_x-pad)/90, (limit_y-pad)/90)
    def axis(lo,hi,u,v):
        count=max(1, math.ceil((hi-lo)/step))
        return sorted({lo+(hi-lo)*i/count for i in range(count+1)} | {u,v})
    xs,ys=axis(pad,limit_x,a[0],b[0]),axis(pad,limit_y,a[1],b[1])
    start=(xs.index(a[0]),ys.index(a[1])); end=(xs.index(b[0]),ys.index(b[1]))
    def xy(node): return (xs[node[0]],ys[node[1]])
    queue=[(0.,0.,start)]; prev={start:None}; costs={start:0.}
    while queue:
        _,cost,node=heappop(queue)
        if node==end:
            path=[]
            while node!=start:
                path.append(xy(node)); node=prev[node]
            path.reverse()
            simplified=[]
            anchor=a
            while path:
                last=next(i for i in range(len(path)-1,-1,-1) if clear(anchor,path[i],obstacles))
                anchor=path[last]; simplified.append(anchor); path=path[last+1:]
            return simplified
        if cost>costs[node]: continue
        x,y=node
        for child in ((x+1,y),(x-1,y),(x,y+1),(x,y-1)):
            if not (0<=child[0]<len(xs) and 0<=child[1]<len(ys)): continue
            origin,dest=xy(node),xy(child)
            new=cost+math.dist(origin,dest)
            if new < costs.get(child,math.inf) and clear(origin,dest,obstacles):
                costs[child]=new; prev[child]=node
                heappush(queue,(new+math.dist(dest,b),new,child))
    return None

