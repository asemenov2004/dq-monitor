// Небольшие удобства интерфейса. Без JavaScript всё тоже работает,
// кроме переключения полей при смене типа проверки.

// Выделяем в меню текущий раздел
for (const link of document.querySelectorAll(".top nav a")) {
  const path = new URL(link.href).pathname;
  const current = path === "/" ? location.pathname === "/" : location.pathname.startsWith(path);
  if (current) {
    link.classList.add("current");
  }
}

// В форме проверки показываем только параметры выбранного типа.
// Скрытые группы выключены (disabled), поэтому их поля не отправляются.
const typeSelect = document.getElementById("check-type");

function showParameters() {
  for (const group of document.querySelectorAll("[data-check-kind]")) {
    const active = group.dataset.checkKind === typeSelect.value;
    group.hidden = !active;
    group.disabled = !active;
  }
}

if (typeSelect) {
  typeSelect.addEventListener("change", showParameters);
  showParameters();
}

// Область batch имеет смысл только у таблицы со столбцом партии (справочники
// проверяются целиком). Сервер это тоже проверяет, здесь только подсказка в форме.
const datasetSelect = document.querySelector("select[name=dataset_id]");

function limitScope() {
  const table = datasetSelect.selectedOptions[0];
  const hasBatch = !table || table.dataset.batch === "yes";
  for (const scope of document.querySelectorAll("select[name=p_scope]")) {
    const batch = scope.querySelector("option[value=batch]");
    if (!batch) {
      continue;
    }
    batch.disabled = !hasBatch;
    if (!hasBatch && scope.value === "batch") {
      scope.value = "table";
      scope.dataset.switched = "yes"; // переключили мы, а не пользователь
    } else if (hasBatch && scope.dataset.switched) {
      scope.value = "batch";
      delete scope.dataset.switched;
    }
  }
}

if (datasetSelect) {
  datasetSelect.addEventListener("change", limitScope);
  limitScope();
}

// Прогон может идти несколько секунд: блокируем кнопку, чтобы не нажали дважды
for (const form of document.querySelectorAll("form[method=post]")) {
  form.addEventListener("submit", () => {
    for (const button of form.querySelectorAll("button[type=submit]")) {
      button.disabled = true;
    }
  });
}
