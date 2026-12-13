"""studio/plan.py — валидатор плана графики и сборщик караоке-чанков."""

import copy
import json
import re
from collections import deque
from pathlib import Path
from typing import Any

# Константы безопасных зон и шрифтов
SAFE_WIDTH_PX: int = 912  # 996 - 84
DEFAULT_FONT_SIZES: dict[str, int] = {
    "HookTitle": 96,
    "PunchWord": 120,
    "ListCard": 56,
    "LowerThird": 60,
}

# Предлоги и союзы для переноса в следующий чанк (п. build_caption_chunks)
PREPOSITIONS: set[str] = {
    "в", "во", "на", "с", "со", "к", "ко", "по", "о", "об", "от", "до",
    "за", "из", "у", "и", "а", "но", "да", "что", "как", "не", "ни",
    "для", "при", "без", "над", "под", "про", "или", "чтобы", "если", "то",
}

_CACHED_SCHEMAS: dict[str, Any] | None = None


def load_schemas(schemas: dict[str, Any] | None = None) -> dict[str, Any]:
    """Загружает schemas.json из motion или возвращает переданный словарь."""
    global _CACHED_SCHEMAS
    if schemas is not None:
        return schemas
    if _CACHED_SCHEMAS is not None:
        return _CACHED_SCHEMAS

    p = Path("/opt/vektor/video-editor/motion/schemas.json")
    if p.exists():
        with open(p, "r", encoding="utf-8") as f:
            _CACHED_SCHEMAS = json.load(f)
            return _CACHED_SCHEMAS
    return {}


def _norm_word(text: str) -> str:
    """Нормализует слово: строчные буквы, без знаков препинания (цифры и % сохраняются)."""
    return re.sub(r"[^\w%]", "", text).lower()


def _is_preposition(text: str) -> bool:
    """Проверяет, является ли слово предлогом или союзом из списка."""
    return _norm_word(text) in PREPOSITIONS


def _ends_with_sentence_punct(text: str) -> bool:
    """Проверяет, заканчивается ли слово знаками завершения фразы (. ! ? … ...)."""
    t = text.rstrip()
    return t.endswith((".", "!", "?", "…")) or t.endswith("...")


def estimate_char_width_em(ch: str, font_widths: dict[str, float] | None = None) -> float:
    """Оценивает ширину символа в em по правилу п. 9 и контексту TASK-PLAN."""
    if font_widths and ch in font_widths:
        return font_widths[ch]
    if ch == " ":
        return 0.3
    if ch.isdigit():
        return 0.6
    # Заглавная кириллица
    if ("\u0410" <= ch <= "\u042f") or ch == "\u0401":
        return 0.82
    # Строчная кириллица
    if ("\u0430" <= ch <= "\u044f") or ch == "\u0451":
        return 0.62
    # Латиница или другие символы
    if ch.isupper():
        return 0.82
    if ch.islower():
        return 0.62
    return 0.6


def estimate_string_width_px(
    text: str, font_size: float, font_widths: dict[str, float] | None = None
) -> float:
    """Оценивает пиксельную ширину строки."""
    return sum(estimate_char_width_em(c, font_widths) for c in text) * font_size


def free_zones(
    face_zones: list[dict[str, Any]],
    start_ms: int,
    end_ms: int,
    allowed: list[str],
) -> list[str]:
    """Возвращает свободные зоны из allowed, не занятые лицом на [start_ms, end_ms]."""
    occupied: set[str] = set()
    for fz in face_zones:
        fz_start = int(fz.get("startMs", 0))
        fz_end = int(fz.get("endMs", 0))
        if max(start_ms, fz_start) < min(end_ms, fz_end):
            for z in fz.get("zones", []):
                occupied.add(z)
    return [z for z in allowed if z not in occupied]


def build_caption_chunks(
    words: list[dict[str, Any]],
    *,
    max_words: int = 4,
    max_chars: int = 32,
    max_seconds: float = 2.4,
    emphasis: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Формирует караоке-чанки согласно правилам TASK-PLAN."""
    if not words:
        return []

    # Нормализуем список emphasis
    emph_set: set[str] = set()
    if emphasis:
        for e in emphasis:
            ne = _norm_word(e)
            if ne:
                emph_set.add(ne)

    # Нормализуем входные слова
    clean_words: list[dict[str, Any]] = []
    for w in words:
        txt = str(w.get("text", w.get("word", "")))
        st = float(w.get("start", 0.0))
        en = float(w.get("end", 0.0))
        if en < st:
            en = st
        clean_words.append({"text": txt, "start": st, "end": en})

    pending = deque(clean_words)
    raw_chunks: list[list[dict[str, Any]]] = []
    cur_chunk: list[dict[str, Any]] = []

    while pending:
        if not cur_chunk:
            cur_chunk.append(pending.popleft())

        # Если в очереди больше нет слов, выходим из цикла
        if not pending:
            break

        next_w = pending[0]
        # Проверяем условия закрытия текущего чанка перед добавлением следующего слова
        test_text = " ".join(item["text"] for item in cur_chunk + [next_w])
        test_dur = next_w["end"] - cur_chunk[0]["start"]
        pause = next_w["start"] - cur_chunk[-1]["end"]

        should_close = (
            len(cur_chunk) >= max_words
            or len(test_text) > max_chars
            or test_dur > max_seconds
            or _ends_with_sentence_punct(cur_chunk[-1]["text"])
            or pause > 0.600001
        )

        if should_close:
            # Правило предлогов и союзов:
            # перенести слово в следующий чанк (если чанк станет пустым — оставить как есть)
            while len(cur_chunk) > 1 and _is_preposition(cur_chunk[-1]["text"]):
                popped = cur_chunk.pop()
                pending.appendleft(popped)

            raw_chunks.append(cur_chunk)
            cur_chunk = []
        else:
            cur_chunk.append(pending.popleft())

    if cur_chunk:
        # Для последнего чанка: если оканчивается предлогом и больше 1 слова, переносим
        while len(cur_chunk) > 1 and _is_preposition(cur_chunk[-1]["text"]):
            popped = cur_chunk.pop()
            pending.appendleft(popped)
        raw_chunks.append(cur_chunk)

        # Если что-то было отброшено в pending из последнего чанка, сформируем финальный чанк
        if pending:
            raw_chunks.append(list(pending))

    # Преобразуем группы слов в итоговый формат чанков
    result: list[dict[str, Any]] = []
    for chunk_words in raw_chunks:
        if not chunk_words:
            continue
        start_sec = round(chunk_words[0]["start"], 2)
        end_sec = round(chunk_words[-1]["end"], 2)
        dur_sec = round(end_sec - start_sec, 2)
        words_formatted = [
            {
                "text": w["text"],
                "emphasis": _norm_word(w["text"]) in emph_set,
            }
            for w in chunk_words
        ]
        result.append({
            "start": start_sec,
            "end": end_sec,
            "duration": dur_sec,
            "text": " ".join(w["text"] for w in chunk_words),
            "words": words_formatted,
            "approx_timing": False,
        })

    return result


def _validate_schema_props(
    template: str,
    props: dict[str, Any],
    tmpl_schema: dict[str, Any],
    idx: int,
) -> list[str]:
    """Валидирует свойства props шаблона по JSON Schema (п. 1 правил)."""
    errors: list[str] = []

    # 1. Обязательные поля
    for req in tmpl_schema.get("required", []):
        if req not in props or props[req] is None:
            errors.append(f"Элемент {idx} ({template}): отсутствует обязательное поле props.{req}")

    # 2. additionalProperties
    properties_schema = tmpl_schema.get("properties", {})
    if tmpl_schema.get("additionalProperties") is False:
        for k in props:
            if k not in properties_schema:
                errors.append(f"Элемент {idx} ({template}): неизвестное свойство props.{k}")

    # 3. Проверка типов, enum, диапазонов
    for k, v in props.items():
        if k not in properties_schema:
            continue
        p_def = properties_schema[k]
        exp_type = p_def.get("type")

        # Проверка базовых типов
        if exp_type == "string":
            if not isinstance(v, str):
                errors.append(
                    f"Элемент {idx} ({template}): props.{k} должно быть строкой, получено {type(v).__name__}"
                )
                continue
            if "minLength" in p_def and len(v) < p_def["minLength"]:
                errors.append(
                    f"Элемент {idx} ({template}): длина props.{k} меньше минимальной {p_def['minLength']}"
                )
            if "maxLength" in p_def and len(v) > p_def["maxLength"]:
                errors.append(
                    f"Элемент {idx} ({template}): длина props.{k} ({len(v)}) превышает максимум {p_def['maxLength']}"
                )

        elif exp_type == "number":
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                errors.append(
                    f"Элемент {idx} ({template}): props.{k} должно быть числом, получено {type(v).__name__}"
                )
                continue
            if "minimum" in p_def and v < p_def["minimum"]:
                errors.append(
                    f"Элемент {idx} ({template}): значение props.{k} ({v}) меньше минимума {p_def['minimum']}"
                )
            if "maximum" in p_def and v > p_def["maximum"]:
                errors.append(
                    f"Элемент {idx} ({template}): значение props.{k} ({v}) больше максимума {p_def['maximum']}"
                )

        elif exp_type == "boolean":
            if not isinstance(v, bool):
                errors.append(
                    f"Элемент {idx} ({template}): props.{k} должно быть boolean, получено {type(v).__name__}"
                )
                continue

        elif exp_type == "array":
            if not isinstance(v, list):
                errors.append(
                    f"Элемент {idx} ({template}): props.{k} должно быть списком, получено {type(v).__name__}"
                )
                continue
            if "minItems" in p_def and len(v) < p_def["minItems"]:
                errors.append(
                    f"Элемент {idx} ({template}): список props.{k} содержит меньше элементов ({len(v)}), чем минимум {p_def['minItems']}"
                )
            if "maxItems" in p_def and len(v) > p_def["maxItems"]:
                errors.append(
                    f"Элемент {idx} ({template}): список props.{k} содержит больше элементов ({len(v)}), чем максимум {p_def['maxItems']}"
                )

            item_schema = p_def.get("items", {})
            if isinstance(item_schema, dict):
                for item_idx, it_val in enumerate(v):
                    if item_schema.get("type") == "string":
                        if not isinstance(it_val, str):
                            errors.append(
                                f"Элемент {idx} ({template}): элемент {item_idx} в props.{k} должен быть строкой"
                            )
                        elif "maxLength" in item_schema and len(it_val) > item_schema["maxLength"]:
                            errors.append(
                                f"Элемент {idx} ({template}): элемент {item_idx} в props.{k} превышает maxLength={item_schema['maxLength']}"
                            )
                    elif item_schema.get("type") == "object":
                        if not isinstance(it_val, dict):
                            errors.append(
                                f"Элемент {idx} ({template}): элемент {item_idx} в props.{k} должен быть объектом"
                            )
                        else:
                            for it_req in item_schema.get("required", []):
                                if it_req not in it_val:
                                    errors.append(
                                        f"Элемент {idx} ({template}): элемент {item_idx} в props.{k} не содержит обязательное поле '{it_req}'"
                                    )

        elif exp_type == "object":
            if not isinstance(v, dict):
                errors.append(
                    f"Элемент {idx} ({template}): props.{k} должно быть объектом, получено {type(v).__name__}"
                )
                continue

        # Проверка enum
        if "enum" in p_def and v not in p_def["enum"]:
            errors.append(
                f"Элемент {idx} ({template}): недопустимое значение '{v}' для props.{k}. Допустимые: {p_def['enum']}"
            )

    return errors


def _shape_hints(plan: dict) -> list[str]:
    """Common wrong shapes get a precise hint instead of 'unknown template None'."""
    hints: list[str] = []
    for idx, it in enumerate(plan.get("items") or []):
        if not isinstance(it, dict):
            continue
        wrong = []
        if "template" not in it and "type" in it:
            wrong.append("поле шаблона называется template, не type")
        if "durationMs" not in it and "endMs" in it:
            wrong.append("длительность задаётся durationMs (endMs − startMs), не endMs")
        if "props" not in it and any(k in it for k in ("text", "lines", "items", "title", "zone", "style")):
            wrong.append("text/lines/zone/style кладутся внутрь props")
        if wrong:
            hints.append(f"Элемент {idx}: " + "; ".join(wrong) + ". Формат: {\"template\": \"PunchWord\", \"startMs\": 13100, "
                         "\"durationMs\": 1200, \"props\": {\"text\": \"НЮАНСЫ\", \"style\": \"yellow\", \"zone\": \"top\"}}")
    if isinstance(plan.get("style"), dict):
        hints.append("style — строка clean|bold|warm-film, не объект")
    return hints


def validate_plan(
    plan: dict[str, Any],
    *,
    duration_ms: int,
    words: list[dict[str, Any]],
    face_zones: list[dict[str, Any]],
    schemas: dict[str, Any] | None = None,
    font_widths: dict[str, float] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """
    Валидирует план графики и возвращает (errors, normalized_plan).
    errors пуст — план принят.
    """
    loaded_schemas = load_schemas(schemas)
    valid_templates = {k for k, v in loaded_schemas.items() if not k.startswith("$") and isinstance(v, dict)}

    errors: list[str] = []

    hints = _shape_hints(plan) if isinstance(plan, dict) else []
    if hints:
        return hints, {}
    # 1. Построение normalized_plan (п. API)
    normalized_plan = copy.deepcopy(plan)
    plan_style = normalized_plan.get("style", "clean")
    normalized_plan.setdefault("style", plan_style)
    normalized_plan.setdefault("captions", {"enabled": False})

    items = normalized_plan.get("items", [])
    if not isinstance(items, list):
        errors.append("План: поле 'items' должно быть списком")
        return errors, normalized_plan

    # Нормализуем поля элементов
    for idx, item in enumerate(items):
        tmpl = item.get("template")
        item_dur = item.get("durationMs")
        props = item.setdefault("props", {})

        # Подставляем props.durationMs из элемента, если его нет
        if "durationMs" not in props and item_dur is not None:
            props["durationMs"] = item_dur

        # props.style по умолчанию из плана
        if "style" not in props or not props["style"]:
            props["style"] = plan_style

        # zone по умолчанию из схемы
        if tmpl in loaded_schemas:
            tmpl_schema = loaded_schemas[tmpl]
            zone_prop = tmpl_schema.get("properties", {}).get("zone", {})
            default_zone = zone_prop.get("default")
            if not default_zone:
                enums = zone_prop.get("enum", [])
                default_zone = enums[0] if enums else ("captions" if tmpl == "KaraokeCaptions" else "top")
            if "zone" not in props or not props["zone"]:
                props["zone"] = default_zone

        # Нормализация HookTitle в верхний регистр
        if tmpl == "HookTitle":
            if "lines" in props and isinstance(props["lines"], list):
                props["lines"] = [l.upper() if isinstance(l, str) else l for l in props["lines"]]
            if "text" in props and isinstance(props["text"], str):
                props["text"] = props["text"].upper()

    # Сортировка items по startMs
    normalized_plan["items"].sort(key=lambda x: (x.get("startMs", 0), x.get("durationMs", 0)))

    # Множество распознанных слов для проверки присутствия в речи
    spoken_word_set = {
        _norm_word(w.get("text", w.get("word", "")))
        for w in words
        if _norm_word(w.get("text", w.get("word", "")))
    }

    # 10. Если captions.enabled и есть элемент KaraokeCaptions в items — ошибка
    captions_cfg = normalized_plan.get("captions", {})
    if isinstance(captions_cfg, dict) and captions_cfg.get("enabled"):
        for idx, item in enumerate(items):
            if item.get("template") == "KaraokeCaptions":
                errors.append(
                    f"Элемент {idx} (KaraokeCaptions): караоке добавляет студия, в items его не писать."
                )

    # Валидация каждого элемента по правилам 1, 2, 3, 9
    for idx, item in enumerate(items):
        template = item.get("template")
        start_ms = item.get("startMs")
        duration_ms_item = item.get("durationMs")
        props = item.get("props", {})

        # Правило 1: template известен
        if template not in valid_templates:
            errors.append(
                f"Элемент {idx} ({template}): неизвестный шаблон '{template}'. Допустимые: {sorted(valid_templates)}"
            )
            continue

        tmpl_schema = loaded_schemas[template]

        # Валидация props по схеме шаблона
        schema_errs = _validate_schema_props(template, props, tmpl_schema, idx)
        errors.extend(schema_errs)

        # Правило 2: startMs ≥ 0, durationMs ≥ 400, startMs + durationMs ≤ duration_ms + 100
        if start_ms is None or not isinstance(start_ms, (int, float)) or start_ms < 0:
            errors.append(
                f"Элемент {idx} ({template}): startMs ({start_ms}) должен быть неотрицательным числом (startMs ≥ 0)."
            )
        effective_dur = duration_ms_item if duration_ms_item is not None else props.get("durationMs")
        if effective_dur is None or not isinstance(effective_dur, (int, float)) or effective_dur < 400:
            errors.append(
                f"Элемент {idx} ({template}): durationMs ({effective_dur}) должен быть не менее 400 мс (durationMs ≥ 400)."
            )
        if (
            isinstance(start_ms, (int, float))
            and isinstance(effective_dur, (int, float))
            and (start_ms + effective_dur > duration_ms + 100)
        ):
            errors.append(
                f"Элемент {idx} ({template}): окончание {start_ms + effective_dur} мс превышает хронометраж "
                f"ролика {duration_ms} мс (+100 мс допуск). Сократите или сдвиньте элемент."
            )

        # Правило 3: Зона
        zone = props.get("zone")
        zone_enum = tmpl_schema.get("properties", {}).get("zone", {}).get("enum", [])

        # Определение допустимых зон
        if template in ("HookTitle", "PunchWord"):
            allowed_zones = ["top", "middle"]
        elif template == "KaraokeCaptions":
            allowed_zones = ["captions"]
        else:
            allowed_zones = [z for z in zone_enum if z != "captions"]

        if zone == "captions" and template != "KaraokeCaptions":
            errors.append(
                f"Элемент {idx} ({template}): зона 'captions' допустима только для KaraokeCaptions."
            )
        elif zone not in allowed_zones:
            errors.append(
                f"Элемент {idx} ({template}): зона '{zone}' недопустима для шаблона. "
                f"Допустимые зоны: {allowed_zones}"
            )
        else:
            # Проверка перекрытия лица
            if isinstance(start_ms, (int, float)) and isinstance(effective_dur, (int, float)):
                item_start = int(start_ms)
                item_end = int(start_ms + effective_dur)
                face_blocked = False
                for fz in face_zones:
                    fz_s = int(fz.get("startMs", 0))
                    fz_e = int(fz.get("endMs", 0))
                    if max(item_start, fz_s) < min(item_end, fz_e):
                        if zone in fz.get("zones", []):
                            face_blocked = True
                            break

                if face_blocked:
                    free_z = free_zones(face_zones, item_start, item_end, allowed_zones)
                    if free_z:
                        errors.append(
                            f"Элемент {idx} ({template}): закрывает лицо в зоне '{zone}'. "
                            f"Свободные зоны: {', '.join(free_z)}"
                        )
                    else:
                        errors.append(
                            f"Элемент {idx} ({template}): закрывает лицо в зоне '{zone}'. "
                            f"Свободных зон нет, сдвинь во времени или убери."
                        )

        # Правило 9: Оценка ширины текста для HookTitle, PunchWord, ListCard, LowerThird
        if template in DEFAULT_FONT_SIZES:
            font_size = DEFAULT_FONT_SIZES[template]
            lines_to_check: list[str] = []
            if template == "HookTitle":
                lines_val = props.get("lines")
                if isinstance(lines_val, list):
                    lines_to_check = [str(l) for l in lines_val if isinstance(l, str)]
                elif "text" in props and isinstance(props["text"], str):
                    lines_to_check = [props["text"]]
            elif template == "PunchWord":
                if "text" in props and isinstance(props["text"], str):
                    lines_to_check = [props["text"]]
            elif template == "ListCard":
                if "title" in props and isinstance(props["title"], str):
                    lines_to_check.append(props["title"])
                items_val = props.get("items")
                if isinstance(items_val, list):
                    for li in items_val:
                        if isinstance(li, dict) and "text" in li and isinstance(li["text"], str):
                            lines_to_check.append(li["text"])
                        elif isinstance(li, str):
                            lines_to_check.append(li)
            elif template == "LowerThird":
                if "title" in props and isinstance(props["title"], str):
                    lines_to_check.append(props["title"])
                if "subtitle" in props and isinstance(props["subtitle"], str):
                    lines_to_check.append(props["subtitle"])

            for line in lines_to_check:
                w_px = estimate_string_width_px(line, font_size, font_widths)
                if w_px > SAFE_WIDTH_PX:
                    errors.append(
                        f"Элемент {idx} ({template}): текст не влезает, сократи или разбей "
                        f"(ширина '{line}' = {w_px:.1f} px > {SAFE_WIDTH_PX} px)."
                    )

    # Правило 4: Одновременно не больше 2 элементов (без учёта караоке)
    non_karaoke: list[tuple[int, str, int, int]] = []
    for idx, item in enumerate(items):
        if item.get("template") != "KaraokeCaptions":
            s = item.get("startMs")
            d = item.get("durationMs", item.get("props", {}).get("durationMs"))
            if isinstance(s, (int, float)) and isinstance(d, (int, float)):
                non_karaoke.append((idx, str(item.get("template")), int(s), int(s + d)))

    time_points = set()
    for _, _, s, e in non_karaoke:
        time_points.add(s)
        time_points.add(s + 1)

    overlap_reported = False
    for t in sorted(time_points):
        active = [info for info in non_karaoke if info[2] <= t < info[3]]
        if len(active) > 2:
            desc = ", ".join(f"#{i} {tmpl}" for i, tmpl, _, _ in active)
            errors.append(
                f"Одновременно отображается {len(active)} элементов (максимум 2 без учёта караоке) "
                f"на интервале {t} мс: {desc}. Сократите или разнесите элементы."
            )
            overlap_reported = True
            break

    # Правило 4b: одна зона — один элемент в один момент (плашка поверх хука = текст на тексте)
    zoned = []
    for idx, item in enumerate(items):
        if item.get("template") == "KaraokeCaptions":
            continue
        s = item.get("startMs"); d = item.get("durationMs", (item.get("props") or {}).get("durationMs"))
        z = (item.get("props") or {}).get("zone")
        if isinstance(s, (int, float)) and isinstance(d, (int, float)) and z:
            zoned.append((idx, str(item.get("template")), str(z), int(s), int(s + d)))
    for a in range(len(zoned)):
        for b in range(a + 1, len(zoned)):
            ia, ta, za, sa, ea = zoned[a]; ib, tb, zb, sb, eb = zoned[b]
            if za == zb and sa < eb and sb < ea:
                errors.append(
                    f"Элементы {ia} ({ta}) и {ib} ({tb}) одновременно в зоне '{za}' на {max(sa, sb)}–{min(ea, eb)} мс: "
                    f"текст ляжет на текст. Разнеси по времени (например, плашку после хука) или дай им разные зоны."
                )

    # Правило 5: HookTitle
    hook_titles = [(i, it) for i, it in enumerate(items) if it.get("template") == "HookTitle"]
    if len(hook_titles) > 1:
        errors.append(
            f"В плане может быть не больше одного HookTitle, найдено {len(hook_titles)} шт."
        )

    for idx, item in hook_titles:
        s = item.get("startMs", 0)
        d = item.get("durationMs", item.get("props", {}).get("durationMs", 0))
        props = item.get("props", {})

        if isinstance(s, (int, float)) and s > 500:
            errors.append(
                f"Элемент {idx} (HookTitle): startMs={s} превышает 500 мс (HookTitle startMs ≤ 500)."
            )
        if isinstance(d, (int, float)) and (d < 1500 or d > 3000):
            errors.append(
                f"Элемент {idx} (HookTitle): durationMs={d} вне диапазона 1500–3000 мс."
            )

        lines = props.get("lines")
        if lines is None or not isinstance(lines, list):
            errors.append(f"Элемент {idx} (HookTitle): отсутствует обязательное свойство lines (1–3 строки).")
        else:
            if len(lines) < 1 or len(lines) > 3:
                errors.append(
                    f"Элемент {idx} (HookTitle): lines должно содержать от 1 до 3 строк (получено {len(lines)})."
                )
            for l_idx, line in enumerate(lines):
                if not isinstance(line, str):
                    errors.append(f"Элемент {idx} (HookTitle): строка {l_idx + 1} должна быть строкой.")
                elif len(line) > 14:
                    errors.append(
                        f"Элемент {idx} (HookTitle): строка '{line}' превышает 14 знаков ({len(line)} знаков, максимум 14)."
                    )

            # Проверка слов в речи
            missing_words: list[str] = []
            for line in lines:
                if isinstance(line, str):
                    for token in line.split():
                        nt = _norm_word(token)
                        if nt and nt not in spoken_word_set:
                            missing_words.append(token)
            if missing_words:
                errors.append(
                    f"Элемент {idx} (HookTitle): слова {missing_words} отсутствуют в речи ролика (в речи этого нет)."
                )

    # Правило 6: PunchWord
    punch_words: list[tuple[int, dict[str, Any], int]] = []
    for idx, item in enumerate(items):
        if item.get("template") == "PunchWord":
            s = item.get("startMs", 0)
            punch_words.append((idx, item, int(s) if isinstance(s, (int, float)) else 0))

    punch_words_sorted = sorted(punch_words, key=lambda x: x[2])
    for k in range(len(punch_words_sorted) - 1):
        i1, _, s1 = punch_words_sorted[k]
        i2, _, s2 = punch_words_sorted[k + 1]
        diff = s2 - s1
        if diff < 8000:
            errors.append(
                f"Элемент {i2} (PunchWord): не чаще одного PunchWord на 8 с "
                f"(между #{i1} и #{i2} интервал {diff} мс < 8000 мс)."
            )

    for idx, item, s in punch_words:
        props = item.get("props", {})
        text = props.get("text")
        if not isinstance(text, str):
            continue
        if len(text) > 16:
            errors.append(
                f"Элемент {idx} (PunchWord): text '{text}' превышает 16 знаков ({len(text)} знаков, максимум 16)."
            )

        norm_pw = _norm_word(text)
        if not norm_pw:
            continue

        occurrences: list[tuple[float, float, str]] = []
        for w in words:
            wt = str(w.get("text", w.get("word", "")))
            if _norm_word(wt) == norm_pw:
                ws = float(w.get("start", 0)) * 1000
                we = float(w.get("end", 0)) * 1000
                occurrences.append((ws, we, wt))

        if not occurrences:
            errors.append(
                f"Элемент {idx} (PunchWord): слово '{text}' отсутствует в речи ролика (в речи этого нет)."
            )
        else:
            in_range = any(max(s - 1500, ws) <= min(s + 1500, we) for ws, we, _ in occurrences)
            if not in_range:
                nearest = min(occurrences, key=lambda occ: min(abs(occ[0] - s), abs(occ[1] - s)))
                near_ms = int(round(nearest[0]))
                errors.append(
                    f"Элемент {idx} (PunchWord): слово '{text}' не звучит в пределах ±1500 мс от startMs={s} мс. "
                    f"Ближайшее совпадение в речи на {near_ms} мс ('{nearest[2]}')."
                )

    # Правило 7: Counter
    for idx, item in enumerate(items):
        if item.get("template") == "Counter":
            props = item.get("props", {})
            to_val = props.get("toValue")
            if to_val is None or not isinstance(to_val, (int, float)) or isinstance(to_val, bool):
                continue
            val_str = str(int(to_val)) if (isinstance(to_val, int) or (isinstance(to_val, float) and to_val.is_integer())) else str(to_val)
            found = False
            for w in words:
                wt = str(w.get("text", w.get("word", "")))
                norm_wt = _norm_word(wt)
                if val_str in wt or val_str in norm_wt:
                    found = True
                    break
            if not found:
                errors.append(
                    f"Элемент {idx} (Counter): значение toValue={to_val} не звучит в речи "
                    f"(в словах ролика нет числа '{val_str}')."
                )

    # Правило 8: ListCard
    for idx, item in enumerate(items):
        if item.get("template") == "ListCard":
            props = item.get("props", {})
            card_items = props.get("items")
            if not isinstance(card_items, list):
                continue
            if len(card_items) < 2 or len(card_items) > 5:
                errors.append(
                    f"Элемент {idx} (ListCard): должно быть от 2 до 5 пунктов (получено {len(card_items)})."
                )
            for li_idx, li in enumerate(card_items):
                li_text = li.get("text", "") if isinstance(li, dict) else str(li)
                if len(li_text) > 18:
                    errors.append(
                        f"Элемент {idx} (ListCard): пункт {li_idx + 1} '{li_text}' превышает 18 знаков ({len(li_text)} знаков)."
                    )

    return errors, normalized_plan
