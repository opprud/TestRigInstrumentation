# Test 11 — Foodlube High Torq 150, 60 kg (målt ca. 60,1 kg), slæbering tilsluttet, 1 V bias

Run `20261201_083638`, 2026-12-01 08:36 → 22:51 (855 min, `duration_reached`). Azure: `eceherning/20261201_083638/`, h5 3 712 196 120 B, MD5 `5c6cc034b471` verificeret; 4 sidecars ok. Oliedato i h5 `/metadata/lubricant` re-stemplet til 2026-12-01 før upload.

## Forløb og gyldighed
- **4273 sweeps af 4275 planlagt** (sweep_000..sweep_4272), 0 sprunget over, ingen huller. Run-tiden udløb to sweeps før planlagt antal.
- SP-middel 1,00 V = bias hele vejen.
- **Varmen var af ca. 22:25–22:27 til 22:51** (VPS-watchdog skar relæet efter heartbeat-fejl, wlan0-IP på Pi'en tabt kl. 22:25:31). PV faldt 95 → 42 °C under SV 100 °C-trinnet. Alle sweeps efter ca. 22:25 er ekskluderet i tabellen nedenfor.
- **N/A for Test 11:** 2500–3000 rpm ved 100 °C (PV nåede aldrig 98 °C). 1800/100 er med, men kun 2 af 5 gyldige sweeps brugt, og spredningen er stor (±15 %).
- Klemmelast: 60,08 kg ved start, 51,35 kg ved slut (`mass_g`), drift som ved tidligere kørsler. Brug `mass_g(t)`.
- Smøring: Foodlube High Torq 150, dato 2026-12-01, nominel mængde (ikke præcist doseret).
- Gulv (0 rpm, varm 100 °C): UL 0,0018 V, AE 0,0132 V — samme som Test 10 (0,0018 / 0,0138) og Keratech 60 kg (0,0018 / 0,0117).

## AE/UL rms (V), 2–4 sweeps pr. celle, stride 3, gyldige sweeps (ekskl. efter 22:25)

| rpm / °C | AE Test 11 (HT150 60 kg) | AE Test 8 (H1 60 kg) | AE Keratech 60 kg | AE Test 10 (HT150 14 kg) | UL Test 11 | UL Test 8 | UL Keratech 60 kg | UL Test 10 |
|---|---|---|---|---|---|---|---|---|
| 0 / 100 (gulv) | 0,013 | 0,013 | 0,012 | 0,014 | 0,0018 | 0,0019 | 0,0018 | 0,0018 |
| 1800 / 40 | 0,023 | 0,036 | 0,035 | 0,016 | 0,0078 | 0,0130 | 0,0133 | 0,0117 |
| 1800 / 70 | 0,031 | 0,047 | 0,041 | 0,022 | 0,0068 | 0,0118 | 0,0108 | 0,0109 |
| 1800 / 100 (2 af 5 sweeps) | 0,082 ±0,012 | 0,092 | 0,064 | 0,038 | 0,0089 | 0,0105 | 0,0116 | 0,0080 |
| 2960 / 40 | 0,047 | 0,063 | 0,064 | 0,029 | 0,0116 | 0,0185 | 0,0206 | 0,0128 |
| 2960 / 70 | 0,060 | 0,076 | 0,081 | 0,043 | 0,0073 | 0,0155 | 0,0176 | 0,0115 |
| 2960 / 100 | **N/A** | 0,151 | 0,157 | 0,058 | N/A | 0,0140 | 0,0163 | 0,0104 |

Test 10-tallene er omberegnet med samme metode (de afviger op til ca. 8 % fra tabellen i `RUN_20261124_HIGH_TORQ_150_14KG.md`, inden for spredningen).

## Sammenligning (AE, Test 11 ift. anden kørsel)
- **Mod H1 (Test 8, samme 60 kg):** −35 % ved 1800/40, −33 % ved 1800/70, −25 % ved 2960/40, −21 % ved 2960/70, −11 % ved 1800/100.
- **Mod Keratech (samme 60 kg):** −33 % ved 1800/40, −23 % ved 1800/70, −26 % ved 2960/40, −27 % ved 2960/70, +28 % ved 1800/100.
- **Mod HT150 ved 14 kg (Test 10):** +40 til +61 % ved 60 kg i de gyldige celler.

## Konklusion (indikation, ikke endeligt)
HT150 har stadig lavere AE end både H1 og Keratech ved 60 kg i 40–70 °C, men fordelen er mindre end ved 14 kg, og AE stiger klart mere, når lasten går fra 14 til 60 kg. Gulvene er ens, så forskellen kommer ikke fra målekæden. 1800/100 er svagt belagt, og 2960/100 er ikke brugbart for Test 11. Forbehold: 2–4 sweeps pr. celle, last driver med temperatur, nominel smøremængde, og Test 11 har et ureguleret sidste 100 °C-trin.
