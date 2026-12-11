import sys, h5py, numpy as np, csv
from scipy.signal import butter, sosfiltfilt, hilbert
h5, out = sys.argv[1], sys.argv[2]
sos = butter(4, [480e3, 506e3], btype='band', fs=5e6, output='sos')
f = h5py.File(h5, 'r'); S = f['sweeps']
w = csv.writer(open(out, 'w', newline=''))
w.writerow('sweep elapsed rpm_t rpm_m sv pv mass p5 med p95 max f6 f7 raw_vpp'.split())
for k in sorted(S.keys(), key=lambda x: int(x.split('_')[1])):
    g = S[k]; a = g.attrs
    try:
        v = g['SP/voltage'][:]
    except Exception as e:
        continue
    e = 2*np.abs(hilbert(sosfiltfilt(sos, v)))[5000:-5000]
    p = np.percentile(e, [5, 50, 95])
    w.writerow([int(k.split('_')[1]), round(float(a.get('telem_elapsed_sec', -1)), 1), a.get('telem_rpm_target', ''), a.get('telem_rpm_meas', ''),
                a.get('telem_omron_sv_c', ''), a.get('telem_omron_pv_c', ''), a.get('telem_mass_g', ''),
                *[round(x, 4) for x in p], round(e.max(), 4), (e > 6).mean(), (e > 7).mean(), round(np.ptp(v), 3)])
print('done', out)
