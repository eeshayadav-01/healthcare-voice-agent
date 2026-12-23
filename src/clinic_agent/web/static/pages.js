"use strict";
// Architecture page: show one component at a time. Without this script, all of them are shown.
(() => {
  const list = document.querySelector(".partlist");
  if (!list) return;
  const buttons = [...list.querySelectorAll("button")];
  const cards = [...document.querySelectorAll(".part")];

  function show(id) {
    for (const b of buttons) b.setAttribute("aria-pressed", String(b.dataset.part === id));
    for (const c of cards) c.hidden = c.id !== id;
  }

  // Links such as /architecture#speech open that component.
  function fromAddress() {
    const id = location.hash.slice(1);
    if (!cards.some((c) => c.id === id)) return false;
    show(id);
    document.getElementById(id).scrollIntoView();
    return true;
  }

  list.hidden = false;
  list.addEventListener("click", (e) => {
    const id = e.target.dataset.part;
    if (!id) return;
    show(id);
    history.replaceState(null, "", `#${id}`);
    // On a phone the card is below the list.
    if (matchMedia("(max-width: 900px)").matches) document.getElementById(id).focus();
  });
  addEventListener("hashchange", fromAddress);
  if (!fromAddress()) show(cards[0].id);
})();
