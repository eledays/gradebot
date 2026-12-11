const form = document.getElementById("consent");
let timer;
let checking = false;
let submitted = false;

form.addEventListener("submit", (event) => {
  if (submitted) event.preventDefault();
  submitted = true;
  window.clearTimeout(timer);
});

async function check() {
  if (submitted || checking) return;
  window.clearTimeout(timer);
  checking = true;
  try {
    const response = await fetch(form.action + "/status", { cache: "no-store" });
    if (submitted) return;
    if (response.status === 410) {
      submitted = true;
      window.location.replace(form.action);
      return;
    }
    if (response.ok) {
      const { ready } = await response.json();
      if (ready && !submitted) form.requestSubmit();
    }
  } catch {
    // Retry when starting Telegram briefly interrupts the connection.
  } finally {
    checking = false;
    if (!submitted) timer = window.setTimeout(check, 2000);
  }
}

// Browsers can suspend timers while Telegram is in the foreground.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) check();
});
window.addEventListener("focus", check);
window.addEventListener("online", check);
window.addEventListener("pageshow", (event) => {
  if (event.persisted) submitted = false;
  check();
});
