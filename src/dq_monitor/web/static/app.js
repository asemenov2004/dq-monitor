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

// Прогон может идти несколько секунд: блокируем кнопку, чтобы не нажали дважды
for (const form of document.querySelectorAll("form[method=post]")) {
  form.addEventListener("submit", () => {
    for (const button of form.querySelectorAll("button[type=submit]")) {
      button.disabled = true;
    }
  });
}
