# Запрос на проверку

**Задача:** series-ilp-05. **Рецензент:** человек.

Добавлен необязательный режим совместного разбора серий и модули изомеров и кинетики. Подробности — в [implementation_report.md](implementation_report.md), цифры — в [benchmark_report.md](benchmark_report.md).

## На что смотреть

- `src/core/series_ilp/model.py`: веса альтернативы H/D и цены пропусков.
- `src/core/chemistry/fragment_combinations.py`: теперь возможен пустой результат там, где раньше были структуры без COOH/OH.
- `src/core/pipeline/_run.py`: дополненный ключ кэша.
- Формулировки для статьи: нижняя граница — утверждение модели, не доказательство строения.
