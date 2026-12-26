# NOM-HRMS Functional-Group Analyzer

Инструмент для расшифровки масс-спектров природного органического вещества (NOM)  
по данным HPLC-HRMS с дериватизацией дейтерометилированием и дейтероацилированием.

Определяет брутто-формулы, строит диаграммы Ван-Кревелена, находит гомологические  
серии и подсчитывает количество функциональных групп (-COOH, -OH) на молекулу.

---

## 🚀 Быстрый старт (Windows)

> 💡 **Ни Python, ни Git, ни командная строка не нужны.**

1.  **Скачайте `NOM_HRMS_FGA.exe`** со страницы [Releases](https://github.com/MikhaylenkoVS/NOM-HRMS-FGA/releases)

2.  **Запустите** — двойным кликом по `NOM_HRMS_FGA.exe`

3.  Приложение откроется — можно сразу загружать спектры и анализировать.

`NOM_HRMS_FGA.exe` — это полностью автономный файл (~120 МБ), который содержит  
в себе Python, все библиотеки и графический интерфейс. Ничего дополнительно  
устанавливать не требуется.

### ⚠️ Windows SmartScreen

При первом запуске Windows может показать предупреждение  
«**Windows защитил ваш компьютер**» — это нормально для любого нового  
приложения без цифровой подписи:

1. Нажмите **«Подробнее»**
2. Нажмите **«Выполнить в любом случае»**

Приложение безопасно — исходный код открыт (MPL-2.0) и доступен в этом репозитории.

---

## 💻 Установка для разработчиков (Windows / macOS / Linux)

Если вам нужен доступ к исходному коду, API или вы работаете не на Windows.

### Windows

1.  **Установите Python** (≥ 3.10):
    - Скачайте установщик с [python.org/downloads](https://python.org/downloads)
    - **Важно:** при установке отметьте галочку **«Add Python to PATH»**
    - Проверьте: откройте `Командную строку` → `python --version`

2.  **Установите программу** одной командой:
    ```cmd
    pip install git+https://github.com/MikhaylenkoVS/NOM-HRMS-FGA.git
    ```

3.  **Запустите:**
    ```cmd
    nom-hrms-fga
    ```

### macOS

1.  **Установите Python** (≥ 3.10):
    - Скачайте установщик с [python.org/downloads](https://python.org/downloads)
    - Или через Homebrew: `brew install python@3.12`
    - Проверьте: `python3 --version`

2.  **Установите программу:**
    ```bash
    pip3 install git+https://github.com/MikhaylenkoVS/NOM-HRMS-FGA.git
    ```

3.  **Запустите:**
    ```bash
    nom-hrms-fga
    ```
    Если команда не найдена: `python3 -m src`

### Linux (Ubuntu / Debian)

1.  **Установите Python и pip:**
    ```bash
    sudo apt update
    sudo apt install python3 python3-pip python3-tk
    ```

2.  **Установите программу:**
    ```bash
    pip3 install git+https://github.com/MikhaylenkoVS/NOM-HRMS-FGA.git
    ```

3.  **Запустите:**
    ```bash
    nom-hrms-fga
    ```
    Если команда не найдена: `python3 -m src`

### Только CLI (без GUI)

```bash
git clone https://github.com/MikhaylenkoVS/NOM-HRMS-FGA.git
cd NOM-HRMS-FGA
pip install -r requirements.txt
python -m src.core.pipeline --help
```

### Опционально: поддержка ThermoRAW

Только на Windows, требуется [MSFileReader 3.1 SP4](https://thermo.flexnetoperations.com/control/thmo/search?query=MSFileReader):
```bash
pip install ".[raw]"
```

<br>

> 💡 **Проблемы с запуском?** Самая частая причина — Python не добавлен в PATH при установке. Переустановите Python с галочкой «Add Python to PATH».

---

## 📖 Типичные сценарии использования

> Подробное руководство: [docs/user_guide.md](docs/user_guide.md)

### Сценарий 1 — GUI-анализ de novo (рекомендуемый)

1. Запустите `NOM_HRMS_FGA.exe` (Windows) или `nom-hrms-fga` (macOS/Linux)
2. На вкладке **Параметры** укажите три CSV-файла:
   - **Исходный спектр** — недериватизированный образец
   - **Дейтерометилирование** — образец после CD₃-метилирования
   - **Дейтероацилирование** — образец после CD₃CO-ацилирования
3. При необходимости загрузите ThermoRAW-файлы (`.raw`) — автоматически усреднятся в CSV
4. Нажмите **▶ Запустить анализ**
5. Перейдите на вкладки **Спектры**, **Ван-Кревелен**, **Серии**, **Результаты** для визуализации

Изотопные проверки (M+1/M+2, поиск изотопных вариантов, атрибуция сателлитов)
включены по умолчанию — галочки на вкладке **Параметры → Фильтры**. Там же
кнопка **«📋 Список изотопов…»** открывает таблицу изотопов (масса и природная
распространённость) в отдельном окне. Совпавшие изотопные варианты попадают в
колонку `iso_variants` отчёта, а пики-сателлиты исключаются из него.

### Сценарий 2 — CSV-файлы через GUI

Подготовьте CSV со столбцами `m/z` (или `mass`) и `intensity`. Разделитель — запятая или табуляция.

Пример:
```csv
mass,intensity
100.0518,245030.0
101.0597,123410.5
...
```

Затем выполните сценарий 1.

### Сценарий 3 — Python API

```python
from src.core.spectrum_ops import load_spectrum, assign_formulas, denoise
from src.core.pipeline import run_pipeline

# Загрузить, денойзить, назначить формулы
spectrum = load_spectrum("sample.csv")
clean = denoise(spectrum)
assigned = assign_formulas(clean, mode="simple", rel_error_ppm=1.0)

# Или запустить полный конвейер
run_pipeline(
    src_path="original.csv",
    dmet_path="dmet.csv",
    dacet_path="dacet.csv",
)
```

### Сценарий 4 — ThermoRAW → CSV (Windows)

```python
from src.core.raw_bridge import average_raw_to_csv
csv_path = average_raw_to_csv("sample.raw", rt_min=5.0, rt_max=25.0)
```

### Сценарий 5 — только CLI (без GUI)

```bash
python -m src.cli --help

# Полный прогон: исходный + дериватизованные спектры → таблица -COOH/-OH
python -m src.cli \
  --input data/test_sets/set_01/original.csv \
  --dmet  data/test_sets/set_01/deutermethylated.csv \
  --dacet data/test_sets/set_01/deuteroacylated.csv \
  --sep , -o result_set01.xlsx

# Ограничить химию поиска (по умолчанию C, H, O, N, S, P, F, Cl, Br, I)
python -m src.cli --input original.csv --dmet dmet.csv --dacet dacet.csv \
  --element-ranges "C:5-60,H:4-120,O:1-30,N:0-3,S:0-2,Cl:0-1" \
  --isotope-variants -o result_cl.xlsx
```

Кандидаты формул берутся из сжатой базы (`data/formula_db`) — полный прогон
set_01 занимает ~11 с. `--isotope-variants` включает поиск изотопных вариантов
(колонка `iso_variants`); изотопный фильтр включён по умолчанию.

#### Совместный разбор серий (экспериментально)

```bash
pip install -e ".[ilp]"
python tools/calibrate_instrument.py --name my-orbitrap \
  --set S1 original.json dmet.json dacet.json --out my-orbitrap.json
python -m src.cli --input original.json --dmet dmet.json --dacet dacet.json \
  --calibrate-masses --series-engine ilp \
  --instrument-profile my-orbitrap.json -o result.xlsx
```

`--calibrate-masses` исправляет систематическую ошибку масс до назначения
формул. Без неё при смещении больше окна назначения (±1 ppm) формулы неверны;
о смещении от 0.5 ppm программа предупреждает.

К таблице добавляются колонки `ILP_N_COOH*` и `ILP_N_OH*`; прежние `N_COOH` и
`N_OH` не меняются. `_at_least` — групп не меньше k: ступень доказана
собственным сигналом, на синтетике верно не реже чем в 95% случаев
([ADR-0011](.ai/decisions/0011-series-lower-bound.md)), `_min`/`_max` — границы длины, `_likely` и `_P` — самая вероятная длина
и её вероятность. Модель предполагает обмен H/D в производных. Нужна колонка
`noise`, поэтому берите JSON, полученный из RAW. Основание и проверка —
[ADR-0010](.ai/decisions/0010-series-ilp-posterior.md).

Набор элементов и их диапазоны живут в
[`src/configs/constants/formula_search.json`](src/configs/constants/formula_search.json),
изотопные данные — в
[`src/configs/constants/isotope.json`](src/configs/constants/isotope.json);
подробности — в [руководстве пользователя](docs/user_guide.md).

---

## 🧪 Разработка

```bash
git clone https://github.com/MikhaylenkoVS/NOM-HRMS-FGA.git
cd NOM-HRMS-FGA
pip install -e ".[dev]"
pre-commit install

# Запуск тестов
pytest tests/ -q            # все тесты (~2 мин)
pytest tests/ -q -m unit    # только unit-тесты
pytest tests/ -q -m smoke   # только быстрые smoke-тесты
```

### Сборка `.exe`

```bash
python tools/build_exe.py          # сборка NOM_HRMS_FGA.exe (~120 MB)
python tools/build_exe.py --clean  # очистка + сборка
python tools/build_exe.py --test   # сборка + smoke-тест
```

Сборка использует [PyInstaller](https://pyinstaller.org) и конфигурацию из `tools/NOM_HRMS_FGA.spec`.
Автоматическая сборка при создании релиза — `.github/workflows/release_exe.yml`.

---

## 📂 Структура проекта

```
├── src/                    # Исходный код пакета
│   ├── core/               # Ядро: pipeline, spectrum_ops, fragments, molecule
│   ├── configs/            # Конфигурации (pipeline.json, chemistry.json)
│   ├── simulations/        # Генерация синтетических тест-сетов
│   ├── structures/         # Структурные формулы (RDKit), GUI-виджеты
│   ├── testing/            # Smoke-тесты, экспорт артефактов
│   ├── ui/                 # Тема, графики, макет GUI
│   └── app.py              # Главное приложение (GUI)
├── data/
│   ├── ref_data/           # Эталонные данные
│   └── test_sets/          # Синтетические тест-наборы (set_01..set_05)
├── tests/                  # PyTest-тесты (105 шт.)
├── docs/                   # Документация, архитектура, планы
├── external/               # Стороннее ПО (GPL-3.0)
├── .github/workflows/      # CI/CD (автосборка .exe при релизе)
├── assets/                 # Иконка приложения
├── tools/                  # Сборка .exe (PyInstaller)
│   ├── build_exe.py        # Сценарий сборки
│   ├── launcher.py         # Точка входа (crash-safe)
│   └── NOM_HRMS_FGA.spec   # Конфигурация PyInstaller
├── pyproject.toml          # Метаданные пакета, зависимости
└── requirements.txt        # Зависимости (для разработки)
```

---

## 📄 Лицензия

Основной код — **MPL-2.0**. Сторонний код в `external/` — **GPL-3.0** (см. `external/README.md`).

## 🔗 Ссылки

- [Репозиторий](https://github.com/MikhaylenkoVS/NOM-HRMS-FGA)
- [Исходная NOMspectra](https://github.com/kozelkov-ie/NOMspectra)
- [MSFileReader (ThermoRAW)](https://github.com/frallain/pymsfilereader)
