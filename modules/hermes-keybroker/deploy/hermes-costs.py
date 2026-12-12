#!/usr/bin/env python3
"""CLI viewer for ProAI Hermes Fleet Cost & Token Analytics."""
import argparse, json, urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--period", choices=["day", "week", "month", "all"], default="month")
ap.add_argument("--client", default="")
ap.add_argument("--json", action="store_true")
args = ap.parse_args()

url = f"http://127.0.0.1:21000/analytics?period={args.period}" + (f"&client={args.client}" if args.client else "")
data = json.loads(urllib.request.urlopen(url, timeout=10).read().decode("utf-8"))
if args.json:
    print(json.dumps(data, ensure_ascii=False, indent=2))
    raise SystemExit(0)

t = data["totals"]
p_names = {"day": "СЕГОДНЯ (с 00:00 МСК)", "week": "7 ДНЕЙ", "month": "30 ДНЕЙ", "all": "ВСЁ ВРЕМЯ"}
print(f"=== АНАЛИТИКА СЕБЕСТОИМОСТИ HERMES: {p_names.get(args.period, args.period)} ===")
print(f"Живой расход с балансов: ${t['cash_cost_usd']:.4f} (~{t['cash_cost_rub']:.2f} ₽) | Из подписки UnoRouter: ${t['subscription_equiv_usd']:.4f}")
print(f"Токены: {t['total_tokens']:,} (вход {t['prompt_tokens']:,} / выход {t['completion_tokens']:,}) | Запросов: {t['requests']:,}")
print(f"Голос TTS: {t['tts_chars']:,} симв. | STT: {t['stt_calls']} ГС | Картинки: {t['images']} | B-roll Wan3: {t['video_broll_sec']}с | Modal: {t['modal_render_sec']}с\n")
print("По клиентам:")
for c in data["by_client"]:
    print(f"  • {c['label']:24s} ({c['client']:11s}): ${c['cash_cost_usd']:.4f} ({c['cash_cost_rub']:.1f} ₽) + sub ${c['subscription_equiv_usd']:.4f} | tok={c['total_tokens']:,} | tts={c['tts_chars']:,} | img={c['images']} | vid={c['video_broll_sec']}s | modal={c['modal_render_sec']}s")
