// Shows the recorded run one step at a time. Without this file the page is the whole run, from top to bottom.
const steps = [...document.querySelectorAll(".step")];
const tiles = [...document.querySelectorAll(".ledge ol a")];
const back = document.querySelector("#back");
const next = document.querySelector("#next");
const count = document.querySelector("#count");

const asked = () => steps.findIndex((step) => `#${step.id}` === window.location.hash);
const now = () => steps.findIndex((step) => step.classList.contains("is-now"));

function show(index) {
  const title = steps[index].querySelector("h2").textContent;
  steps.forEach((step, each) => step.classList.toggle("is-now", each === index));
  tiles.forEach((tile, each) => {
    if (each === index) tile.setAttribute("aria-current", "step");
    else tile.removeAttribute("aria-current");
  });
  tiles[index].parentElement.parentElement.scrollLeft = tiles[index].offsetLeft - 120;
  // The next picture comes in while this step is read.
  steps[index + 1]?.querySelector("img").removeAttribute("loading");
  back.disabled = index === 0;
  next.textContent = index === steps.length - 1 ? "Start again" : "Next";
  count.innerHTML = "";
  const where = document.createElement("span");
  where.textContent = `${index + 1} of ${steps.length}`;
  const what = document.createElement("span");
  what.className = "heard";
  what.textContent = `: ${title}`;
  count.append(where, what);
}

function go(index) {
  const wanted = (index + steps.length) % steps.length;
  window.history.replaceState(null, "", `#${steps[wanted].id}`);
  show(wanted);
  window.scrollTo(0, 0);
}

back.addEventListener("click", () => go(Math.max(0, now() - 1)));
next.addEventListener("click", () => go(now() + 1));
tiles.forEach((tile, index) =>
  tile.addEventListener("click", (event) => {
    event.preventDefault();
    go(index);
  }),
);
window.addEventListener("hashchange", () => asked() >= 0 && show(asked()));
window.addEventListener("keydown", (event) => {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.target.matches?.("input")) return;
  const wanted = { ArrowRight: now() + 1, ArrowLeft: now() - 1, Home: 0, End: steps.length - 1 }[event.key];
  if (wanted === undefined || wanted < 0 || wanted >= steps.length) return;
  event.preventDefault();
  go(wanted);
});
show(Math.max(0, asked()));
