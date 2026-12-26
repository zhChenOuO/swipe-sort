"use strict";

const form = document.getElementById("login-form");
const msg = document.getElementById("login-msg");

form.onsubmit = async (e) => {
  e.preventDefault();
  const button = form.querySelector("button");
  button.disabled = true;
  msg.textContent = "";
  try {
    const r = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(Object.fromEntries(new FormData(form))),
    });
    if (r.ok) return location.reload();
    const data = await r.json().catch(() => ({}));
    msg.textContent = data.error || `HTTP ${r.status}`;
  } catch {
    msg.textContent = "連不上伺服器";
  }
  button.disabled = false;
};
