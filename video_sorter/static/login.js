(() => {
  "use strict";
  const form = document.getElementById("login-form");
  const error = document.getElementById("error");
  const submit = document.getElementById("submit");

  if (location.protocol !== "https:" && location.hostname !== "127.0.0.1"
      && location.hostname !== "localhost") {
    document.getElementById("insecure").hidden = false;
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.hidden = true;
    submit.disabled = true;
    try {
      const response = await fetch("/api/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: document.getElementById("username").value,
          password: document.getElementById("password").value,
        }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.error || `Login failed (${response.status})`);
      location.replace("/");
    } catch (failure) {
      error.textContent = failure.message;
      error.hidden = false;
      document.getElementById("password").value = "";
      document.getElementById("password").focus();
      submit.disabled = false;
    }
  });
})();
