const navigation = document.querySelector(".navigation");
if (navigation) {
  const mobile = window.matchMedia("(max-width: 860px)");
  const syncMenu = () => { navigation.open = !mobile.matches; };
  syncMenu();
  mobile.addEventListener("change", syncMenu);
}

const picker = document.querySelector(".branch-picker");
if (picker) {
  const search = picker.querySelector("[data-branch-search]");
  const input = search.querySelector("input");
  const choices = [...picker.querySelectorAll(".branch-choices label")];
  const boxes = choices.map(label => label.querySelector("input"));
  const counter = picker.querySelector("[data-selection-count]");
  search.hidden = false;
  input.addEventListener("input", () => {
    const query = input.value.trim().toLocaleLowerCase("ru");
    for (const item of choices) item.hidden = !item.textContent.toLocaleLowerCase("ru").includes(query);
  });
  function updateSelection() {
    const count = boxes.filter(box => box.checked).length;
    counter.textContent = count + " из 5";
    for (const box of boxes) box.disabled = count >= 5 && !box.checked;
  }
  picker.addEventListener("change", updateSelection);
  document.addEventListener("click", event => {
    if (picker.open && !picker.contains(event.target)) picker.open = false;
  });
  picker.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      picker.open = false;
      picker.querySelector("summary").focus();
    }
  });
  updateSelection();
}

const planFilters = document.querySelector("[data-plan-filters]");
if (planFilters) {
  const controls = [...planFilters.querySelectorAll("input:not([type=hidden]), select")];
  const initial = controls.map(control => control instanceof HTMLSelectElement
    ? ([...control.options].find(option => option.defaultSelected) || control.options[0]).value
    : control.defaultValue);
  const pending = document.querySelector("[data-pending-plan]");
  const actions = document.querySelectorAll("[data-plan-accept]");
  const updatePlanState = () => {
    const changed = controls.some((control, index) => control.value !== initial[index]);
    pending.hidden = !changed;
    for (const action of actions) {
      if (action instanceof HTMLButtonElement) action.disabled = changed;
      action.setAttribute("aria-disabled", String(changed));
    }
  };
  planFilters.addEventListener("input", updatePlanState);
  planFilters.addEventListener("change", updatePlanState);
  window.addEventListener("pageshow", updatePlanState);
  for (const action of actions) action.addEventListener("click", event => {
    if (action.getAttribute("aria-disabled") === "true") event.preventDefault();
  });
  updatePlanState();
}

for (const picker of document.querySelectorAll("[data-option-search]")) {
  const search = picker.querySelector("[data-search-input]");
  const input = search.querySelector("input");
  const select = picker.querySelector("select");
  const empty = picker.querySelector("[data-search-empty]");
  const [all, ...branches] = [...select.options];
  const normalize = value => value.trim().toLocaleLowerCase("ru").replaceAll("ё", "е");
  const filter = () => {
    const query = normalize(input.value);
    const selected = select.value;
    const matches = [];
    for (const option of branches) {
      if (normalize(option.textContent).includes(query)) matches.push(option);
    }
    const current = branches.find(option => option.value === selected);
    if (current && !matches.includes(current)) select.replaceChildren(all, current, ...matches);
    else select.replaceChildren(all, ...matches);
    select.value = selected;
    empty.hidden = matches.length > 0;
    return matches;
  };
  search.hidden = false;
  input.addEventListener("input", filter);
  input.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.isComposing) return;
    event.preventDefault();
    const matches = filter();
    if (normalize(input.value) && matches.length === 1) select.value = matches[0].value;
    if (matches.length > 0) select.focus();
  });
}

for (const form of document.querySelectorAll("form[data-wait]")) {
  let busy = false;
  let button;
  let label;
  form.addEventListener("submit", event => {
    if (busy) {
      event.preventDefault();
      return;
    }
    busy = true;
    form.setAttribute("aria-busy", "true");
    button = event.submitter;
    if (button && (!button.name || button.hasAttribute("value"))) {
      label = button.textContent;
      button.textContent = form.dataset.wait;
    }
  });
  window.addEventListener("pageshow", () => {
    if (!busy) return;
    busy = false;
    form.removeAttribute("aria-busy");
    if (label !== undefined) button.textContent = label;
  });
}

if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => navigator.serviceWorker.register("/service-worker.js").catch(() => {}));
}
