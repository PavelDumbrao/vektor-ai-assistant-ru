"""tests/test_plan.py — тесты для studio/plan.py."""

import json
from pathlib import Path
import pytest

from studio.plan import (
    DEFAULT_FONT_SIZES,
    SAFE_WIDTH_PX,
    build_caption_chunks,
    estimate_char_width_em,
    estimate_string_width_px,
    free_zones,
    validate_plan,
)

SCHEMA_PATH = Path("/opt/vektor/video-editor/motion/schemas.json")


@pytest.fixture(scope="module")
def schemas():
    """Загружает настоящий schemas.json; если файла нет — pytest.skip."""
    if not SCHEMA_PATH.exists():
        pytest.skip(f"Схема {SCHEMA_PATH} не найдена")
    with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


# ====================================================================
# Тесты free_zones
# ====================================================================

def test_free_zones_face_in_middle():
    """Лицо в middle весь ролик → для HookTitle свободна только top."""
    face_zones = [{"startMs": 0, "endMs": 10000, "zones": ["middle"]}]
    result = free_zones(face_zones, 0, 2200, allowed=["top", "middle"])
    assert result == ["top"]


def test_free_zones_face_in_top_and_middle():
    """Лицо занимает и top, и middle → свободных зон нет."""
    face_zones = [{"startMs": 0, "endMs": 5000, "zones": ["top", "middle"]}]
    result = free_zones(face_zones, 1000, 3000, allowed=["top", "middle"])
    assert result == []


def test_free_zones_multiple_allowed():
    """Для карточек со списком при лице в middle свободны top и bottom_safe."""
    face_zones = [{"startMs": 0, "endMs": 5000, "zones": ["middle"]}]
    result = free_zones(face_zones, 0, 3000, allowed=["top", "middle", "bottom_safe"])
    assert result == ["top", "bottom_safe"]


# ====================================================================
# Тесты build_caption_chunks
# ====================================================================

def test_build_caption_chunks_max_words():
    """Чанк закрывается при достижении max_words (<=4 слов)."""
    words = [
        {"text": "Раз", "start": 0.0, "end": 0.3},
        {"text": "два", "start": 0.3, "end": 0.6},
        {"text": "три", "start": 0.6, "end": 0.9},
        {"text": "четыре", "start": 0.9, "end": 1.2},
        {"text": "пять", "start": 1.2, "end": 1.5},
        {"text": "шесть", "start": 1.5, "end": 1.8},
    ]
    chunks = build_caption_chunks(words, max_words=4)
    assert len(chunks) == 2
    assert len(chunks[0]["words"]) == 4
    assert chunks[0]["text"] == "Раз два три четыре"
    assert len(chunks[1]["words"]) == 2
    assert chunks[1]["text"] == "пять шесть"


def test_build_caption_chunks_preposition_transfer():
    """Предлог в конце чанка переносится в следующий чанк."""
    words = [
        {"text": "Мы", "start": 0.0, "end": 0.3},
        {"text": "пошли", "start": 0.3, "end": 0.6},
        {"text": "сегодня", "start": 0.6, "end": 0.9},
        {"text": "в", "start": 0.9, "end": 1.1},
        {"text": "кино", "start": 1.1, "end": 1.4},
    ]
    chunks = build_caption_chunks(words, max_words=4)
    assert len(chunks) == 2
    # "в" перенесено в чанк 1
    assert chunks[0]["text"] == "Мы пошли сегодня"
    assert chunks[1]["text"] == "в кино"
    assert chunks[0]["words"][-1]["text"] != "в"
    assert chunks[1]["words"][0]["text"] == "в"


def test_build_caption_chunks_pause_break():
    """Разрыв чанка на паузе > 0.6 с."""
    words = [
        {"text": "Первое", "start": 0.0, "end": 0.5},
        {"text": "предложение", "start": 0.5, "end": 1.0},
        # Пауза 1.8 - 1.0 = 0.8 с > 0.6 с
        {"text": "Второе", "start": 1.8, "end": 2.2},
        {"text": "слово", "start": 2.2, "end": 2.6},
    ]
    chunks = build_caption_chunks(words, max_words=4)
    assert len(chunks) == 2
    assert chunks[0]["text"] == "Первое предложение"
    assert chunks[1]["text"] == "Второе слово"


def test_build_caption_chunks_emphasis_and_format():
    """Проверка выставления emphasis: bool и формата чанков."""
    words = [
        {"text": "Люди", "start": 0.1, "end": 0.4},
        {"text": "в", "start": 0.4, "end": 0.6},
        {"text": "90%,", "start": 0.6, "end": 1.0},
        {"text": "промпты!", "start": 1.0, "end": 1.4},
    ]
    chunks = build_caption_chunks(words, emphasis=["90%", "промпты"])
    assert len(chunks) >= 1
    c0 = chunks[0]
    assert "start" in c0 and "end" in c0 and "duration" in c0 and "text" in c0
    assert c0["approx_timing"] is False

    w_dict = {w["text"]: w["emphasis"] for w in c0["words"]}
    assert w_dict["Люди"] is False
    assert w_dict["в"] is False
    assert w_dict["90%,"] is True
    assert w_dict["промпты!"] is True


def test_build_caption_chunks_empty():
    """Пустой список слов возвращает пустой список чанков."""
    assert build_caption_chunks([]) == []


# ====================================================================
# Тесты правил валидации 1-10
# ====================================================================

# Базовые данные контекста для тестов
BASE_WORDS = [
    {"text": "Люди", "start": 0.0, "end": 0.4},
    {"text": "в", "start": 0.4, "end": 0.6},
    {"text": "90%", "start": 0.6, "end": 1.1},
    {"text": "не", "start": 1.1, "end": 1.3},
    {"text": "умеют", "start": 1.3, "end": 1.8},
    {"text": "писать", "start": 1.8, "end": 2.2},
    {"text": "промпты", "start": 2.2, "end": 2.8},
    {"text": "нюансы", "start": 7.4, "end": 7.8},
    {"text": "тут", "start": 7.8, "end": 8.0},
]
BASE_FACE = [{"startMs": 0, "endMs": 10000, "zones": ["middle"]}]


def test_rule_1_schema_props(schemas):
    """Правило 1: неизвестный шаблон и валидация обязательных полей / enum props."""
    # Отрицательный: неизвестный шаблон
    bad_plan = {
        "style": "clean",
        "items": [{"template": "CrazyOverlay", "startMs": 0, "durationMs": 1000, "props": {}}],
    }
    errs, _ = validate_plan(bad_plan, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("неизвестный шаблон" in e for e in errs)

    # Отрицательный: недопустимый enum в props
    bad_enum_plan = {
        "style": "clean",
        "items": [
            {
                "template": "HookTitle",
                "startMs": 0,
                "durationMs": 2000,
                "props": {"lines": ["ЛЮДИ В 90%"], "style": "invalid_style", "zone": "top"},
            }
        ],
    }
    errs2, _ = validate_plan(bad_enum_plan, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("недопустимое значение" in e for e in errs2)

    # Положительный: правильный шаблон и свойства
    good_plan = {
        "style": "clean",
        "items": [
            {
                "template": "HookTitle",
                "startMs": 0,
                "durationMs": 2000,
                "props": {"lines": ["ЛЮДИ В 90%"], "style": "clean", "zone": "top"},
            }
        ],
    }
    errs3, norm = validate_plan(good_plan, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs3 == []
    assert norm["items"][0]["props"]["durationMs"] == 2000


def test_rule_2_timing_bounds(schemas):
    """Правило 2: startMs >= 0, durationMs >= 400, startMs + durationMs <= duration_ms + 100."""
    # Отрицательный: startMs < 0
    bad_start = {
        "items": [{"template": "PunchWord", "startMs": -100, "durationMs": 1000, "props": {"text": "нюансы", "zone": "top"}}]
    }
    errs, _ = validate_plan(bad_start, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("startMs" in e and "неотрицательным" in e for e in errs)

    # Отрицательный: durationMs < 400
    bad_dur = {
        "items": [{"template": "PunchWord", "startMs": 7400, "durationMs": 200, "props": {"text": "нюансы", "zone": "top"}}]
    }
    errs2, _ = validate_plan(bad_dur, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("durationMs" in e and "400" in e for e in errs2)

    # Отрицательный: превышение длительности ролика + 100 мс
    bad_end = {
        "items": [{"template": "PunchWord", "startMs": 9500, "durationMs": 1000, "props": {"text": "нюансы", "zone": "top"}}]
    }
    errs3, _ = validate_plan(bad_end, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("превышает хронометраж" in e for e in errs3)

    # Положительный: границы в норме
    good = {
        "items": [{"template": "PunchWord", "startMs": 7400, "durationMs": 1200, "props": {"text": "нюансы", "zone": "top"}}]
    }
    errs4, _ = validate_plan(good, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs4 == []


def test_rule_3_zones_and_face_occlusion(schemas):
    """Правило 3: проверка допустимых зон и перекрытия лица с подсказкой свободных зон."""
    # Отрицательный: недопустимая зона captions для HookTitle
    bad_zone = {
        "items": [{
            "template": "HookTitle",
            "startMs": 0,
            "durationMs": 2000,
            "props": {"lines": ["ЛЮДИ В 90%"], "zone": "captions"},
        }]
    }
    errs, _ = validate_plan(bad_zone, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("captions" in e for e in errs)

    # Отрицательный: зона перекрывает лицо, подсказывает top
    blocked_middle = {
        "items": [{
            "template": "HookTitle",
            "startMs": 0,
            "durationMs": 2000,
            "props": {"lines": ["ЛЮДИ В 90%"], "zone": "middle"},
        }]
    }
    errs2, _ = validate_plan(blocked_middle, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("закрывает лицо в зоне 'middle'" in e and "Свободные зоны: top" in e for e in errs2)

    # Отрицательный: лицо перекрывает все зоны
    face_all = [{"startMs": 0, "endMs": 10000, "zones": ["top", "middle"]}]
    errs3, _ = validate_plan(blocked_middle, duration_ms=10000, words=BASE_WORDS, face_zones=face_all, schemas=schemas)
    assert any("Свободных зон нет, сдвинь во времени или убери" in e for e in errs3)

    # Положительный: свободная зона top
    good = {
        "items": [{
            "template": "HookTitle",
            "startMs": 0,
            "durationMs": 2000,
            "props": {"lines": ["ЛЮДИ В 90%"], "zone": "top"},
        }]
    }
    errs4, _ = validate_plan(good, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs4 == []


def test_rule_4_simultaneous_elements_limit(schemas):
    """Правило 4: не более 2 элементов одновременно (без учета караоке)."""
    # Отрицательный: 3 элемента одновременно
    bad_overlap = {
        "items": [
            {"template": "PunchWord", "startMs": 7000, "durationMs": 1000, "props": {"text": "нюансы", "zone": "top"}},
            {"template": "Counter", "startMs": 7200, "durationMs": 1000, "props": {"toValue": 90, "zone": "top"}},
            {"template": "LowerThird", "startMs": 7100, "durationMs": 1000, "props": {"title": "Иван", "zone": "top"}},
        ]
    }
    errs, _ = validate_plan(bad_overlap, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("Одновременно отображается 3 элементов" in e for e in errs)

    # Положительный: 2 элемента одновременно разрешены
    good_overlap = {
        "items": [
            {"template": "PunchWord", "startMs": 7000, "durationMs": 1000, "props": {"text": "нюансы", "zone": "top"}},
            {"template": "Counter", "startMs": 7200, "durationMs": 1000, "props": {"toValue": 90, "zone": "top"}},
        ]
    }
    errs2, _ = validate_plan(good_overlap, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs2 == []


def test_rule_5_hook_title_constraints(schemas):
    """Правило 5: HookTitle <= 1, startMs <= 500, duration 1500-3000, строки <= 14, слова в речи."""
    # Отрицательный: два HookTitle
    two_hooks = {
        "items": [
            {"template": "HookTitle", "startMs": 0, "durationMs": 2000, "props": {"lines": ["ЛЮДИ В 90%"], "zone": "top"}},
            {"template": "HookTitle", "startMs": 200, "durationMs": 2000, "props": {"lines": ["НЕ УМЕЮТ"], "zone": "top"}},
        ]
    }
    errs, _ = validate_plan(two_hooks, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("не больше одного HookTitle" in e for e in errs)

    # Отрицательный: startMs > 500
    late_hook = {
        "items": [
            {"template": "HookTitle", "startMs": 600, "durationMs": 2000, "props": {"lines": ["ЛЮДИ В 90%"], "zone": "top"}}
        ]
    }
    errs2, _ = validate_plan(late_hook, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("превышает 500 мс" in e for e in errs2)

    # Отрицательный: строка > 14 символов
    long_line_hook = {
        "items": [
            {"template": "HookTitle", "startMs": 0, "durationMs": 2000, "props": {"lines": ["ОЧЕНЬ ДЛИННАЯ СТРОКА ХУКА"], "zone": "top"}}
        ]
    }
    errs3, _ = validate_plan(long_line_hook, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("превышает 14 знаков" in e for e in errs3)

    # Отрицательный: слов нет в речи
    not_in_speech_hook = {
        "items": [
            {"template": "HookTitle", "startMs": 0, "durationMs": 2000, "props": {"lines": ["СУПЕР ДЕНЬ"], "zone": "top"}}
        ]
    }
    errs4, _ = validate_plan(not_in_speech_hook, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("в речи этого нет" in e for e in errs4)

    # Положительный: всё корректно + нормализация строк в uppercase
    good_hook = {
        "items": [
            {"template": "HookTitle", "startMs": 100, "durationMs": 2200, "props": {"lines": ["люди в 90%", "не умеют"], "zone": "top"}}
        ]
    }
    errs5, norm = validate_plan(good_hook, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs5 == []
    assert norm["items"][0]["props"]["lines"] == ["ЛЮДИ В 90%", "НЕ УМЕЮТ"]


def test_rule_6_punch_word(schemas):
    """Правило 6: text <= 16 знаков, не чаще одного на 8 с, совпадение в речи +-1500 мс."""
    # Отрицательный: слово звучит на 7400 мс, а PunchWord на 2000 мс (подсказка ближайшего)
    bad_time_pw = {
        "items": [
            {"template": "PunchWord", "startMs": 2000, "durationMs": 1000, "props": {"text": "нюансы", "zone": "top"}}
        ]
    }
    errs, _ = validate_plan(bad_time_pw, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("не звучит в пределах ±1500 мс" in e and "7400" in e for e in errs)

    # Отрицательный: слишком частые PunchWord (< 8000 мс)
    frequent_pw = {
        "items": [
            {"template": "PunchWord", "startMs": 1000, "durationMs": 1000, "props": {"text": "люди", "zone": "top"}},
            {"template": "PunchWord", "startMs": 7000, "durationMs": 1000, "props": {"text": "нюансы", "zone": "top"}},
        ]
    }
    errs2, _ = validate_plan(frequent_pw, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("не чаще одного PunchWord на 8 с" in e for e in errs2)

    # Отрицательный: text > 16 знаков
    long_pw = {
        "items": [
            {"template": "PunchWord", "startMs": 7400, "durationMs": 1000, "props": {"text": "ОЧЕНЬДЛИННОЕСЛОВОБОЛЬШЕ16", "zone": "top"}}
        ]
    }
    errs3, _ = validate_plan(long_pw, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("превышает 16 знаков" in e for e in errs3)

    # Положительный: text <= 16, startMs совпадает с речью в пределах +-1500 мс
    good_pw = {
        "items": [
            {"template": "PunchWord", "startMs": 7400, "durationMs": 1200, "props": {"text": "НЮАНСЫ", "zone": "top"}}
        ]
    }
    errs4, _ = validate_plan(good_pw, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs4 == []


def test_rule_7_counter(schemas):
    """Правило 7: toValue — число, которое звучит в речи."""
    # Отрицательный: числа 42 нет в речи
    bad_counter = {
        "items": [
            {"template": "Counter", "startMs": 500, "durationMs": 2000, "props": {"toValue": 42, "zone": "top"}}
        ]
    }
    errs, _ = validate_plan(bad_counter, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("toValue=42 не звучит в речи" in e for e in errs)

    # Положительный: число 90 звучит как "90%"
    good_counter = {
        "items": [
            {"template": "Counter", "startMs": 500, "durationMs": 2000, "props": {"toValue": 90, "zone": "top"}}
        ]
    }
    errs2, _ = validate_plan(good_counter, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs2 == []


def test_rule_8_list_card(schemas):
    """Правило 8: ListCard 2–5 пунктов, каждый <= 18 знаков."""
    # Отрицательный: 1 пункт (< 2)
    bad_count = {
        "items": [{
            "template": "ListCard",
            "startMs": 1000,
            "durationMs": 3000,
            "props": {
                "title": "Список",
                "items": [{"text": "Пункт 1", "startMs": 1000}],
                "zone": "top",
            },
        }]
    }
    errs, _ = validate_plan(bad_count, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("должно быть от 2 до 5 пунктов" in e for e in errs)

    # Отрицательный: пункт > 18 знаков
    bad_len = {
        "items": [{
            "template": "ListCard",
            "startMs": 1000,
            "durationMs": 3000,
            "props": {
                "title": "Список",
                "items": [
                    {"text": "Короткий пункт", "startMs": 1000},
                    {"text": "Очень длинный пункт списка больше восемнадцати", "startMs": 1500},
                ],
                "zone": "top",
            },
        }]
    }
    errs2, _ = validate_plan(bad_len, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("превышает 18 знаков" in e for e in errs2)

    # Положительный: 3 пункта по 10 знаков
    good = {
        "items": [{
            "template": "ListCard",
            "startMs": 1000,
            "durationMs": 3000,
            "props": {
                "title": "Список",
                "items": [
                    {"text": "Пункт первый", "startMs": 1000},
                    {"text": "Пункт второй", "startMs": 1500},
                ],
                "zone": "top",
            },
        }]
    }
    errs3, _ = validate_plan(good, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs3 == []


def test_rule_9_text_width(schemas):
    """Правило 9: ширина самой длинной строки * кегль > 912 px -> ошибка."""
    # Отрицательный: очень широкая строка в HookTitle (14 заглавных букв * 0.82 em * 96 px = 1102 px > 912 px)
    wide_hook = {
        "items": [{
            "template": "HookTitle",
            "startMs": 0,
            "durationMs": 2000,
            "props": {"lines": ["ПРОМПТЫПРОМПТЫ"], "zone": "top"},
        }]
    }
    errs, _ = validate_plan(wide_hook, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("текст не влезает, сократи или разбей" in e for e in errs)

    # Положительный: короткая строка
    good_hook = {
        "items": [{
            "template": "HookTitle",
            "startMs": 0,
            "durationMs": 2000,
            "props": {"lines": ["ПРОМПТЫ"], "zone": "top"},
        }]
    }
    errs2, _ = validate_plan(good_hook, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs2 == []


def test_rule_10_captions_enabled_conflict(schemas):
    """Правило 10: captions.enabled + KaraokeCaptions в items — ошибка."""
    # Отрицательный: captions.enabled=True и KaraokeCaptions в items
    conflict_plan = {
        "style": "clean",
        "captions": {"enabled": True},
        "items": [{
            "template": "KaraokeCaptions",
            "startMs": 0,
            "durationMs": 2000,
            "props": {
                "words": [{"text": "Привет", "startMs": 0, "endMs": 500}],
                "durationMs": 2000,
                "zone": "captions",
            },
        }],
    }
    errs, _ = validate_plan(conflict_plan, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert any("караоке добавляет студия, в items его не писать" in e for e in errs)

    # Положительный: captions.enabled=False или другой шаблон
    no_conflict_plan = {
        "style": "clean",
        "captions": {"enabled": False},
        "items": [{
            "template": "PunchWord",
            "startMs": 7400,
            "durationMs": 1000,
            "props": {"text": "нюансы", "zone": "top"},
        }],
    }
    errs2, _ = validate_plan(no_conflict_plan, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs2 == []


def test_normalized_plan_sorting_and_defaults(schemas):
    """Проверка нормализации: заполнение style, durationMs, zone и сортировка по startMs."""
    plan = {
        "style": "warm-film",
        "items": [
            {"template": "PunchWord", "startMs": 7400, "durationMs": 1000, "props": {"text": "нюансы"}},
            {"template": "HookTitle", "startMs": 0, "durationMs": 2000, "props": {"lines": ["люди в 90%"]}},
        ],
    }
    errs, norm = validate_plan(plan, duration_ms=10000, words=BASE_WORDS, face_zones=BASE_FACE, schemas=schemas)
    assert errs == []
    # Сортировка по startMs: HookTitle (0) должен быть первым, PunchWord (7400) вторым
    assert norm["items"][0]["template"] == "HookTitle"
    assert norm["items"][1]["template"] == "PunchWord"
    # Заполнение style по умолчанию из плана
    assert norm["items"][0]["props"]["style"] == "warm-film"
    assert norm["items"][1]["props"]["style"] == "warm-film"
    # Заполнение zone по умолчанию из схемы
    assert norm["items"][0]["props"]["zone"] == "top"
    assert norm["items"][1]["props"]["zone"] == "top"
    # durationMs перенесено в props
    assert norm["items"][0]["props"]["durationMs"] == 2000
    assert norm["items"][1]["props"]["durationMs"] == 1000
    # HookTitle lines в верхнем регистре
    assert norm["items"][0]["props"]["lines"] == ["ЛЮДИ В 90%"]


def test_same_zone_items_must_not_overlap_in_time():
    import json
    from pathlib import Path
    import pytest
    schemas_path = Path("/opt/vektor/video-editor/motion/schemas.json")
    if not schemas_path.exists():
        pytest.skip("no schemas")
    from studio import plan
    fz = [{"startMs": 0, "endMs": 20000, "zones": ["middle"]}]
    words = [{"text": "люди", "start": 0.1, "end": 0.4}, {"text": "90%", "start": 0.5, "end": 0.9}, {"text": "промты", "start": 1.0, "end": 1.5},
             {"text": "90%", "start": 2.7, "end": 3.0}]
    p = {"style": "clean", "captions": {"enabled": True}, "items": [
        {"template": "HookTitle", "startMs": 0, "durationMs": 2200, "props": {"lines": ["ЛЮДИ 90%", "ПРОМТЫ"], "zone": "top"}},
        {"template": "PunchWord", "startMs": 400, "durationMs": 1000, "props": {"text": "90%", "style": "yellow", "zone": "top"}}]}
    errs, _ = plan.validate_plan(p, duration_ms=20000, words=words, face_zones=fz, schemas=json.loads(schemas_path.read_text()))
    assert any("одновременно в зоне 'top'" in e for e in errs), errs
    p["items"][1]["startMs"] = 2600
    errs, _ = plan.validate_plan(p, duration_ms=20000, words=words, face_zones=fz, schemas=json.loads(schemas_path.read_text()))
    assert not any("одновременно в зоне" in e for e in errs), errs
