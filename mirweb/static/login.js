// Sign-in form: POST /api/login as JSON with the X-Requested-With header the server requires.
const form = document.getElementById("login");
const msg = document.getElementById("msg");

form.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  msg.textContent = "";
  const data = new FormData(form);
  let r;
  try {
    r = await fetch("/api/login", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Requested-With": "mirweb" },
      body: JSON.stringify({ user: data.get("user"), password: data.get("password") }),
    });
  } catch (e) {
    msg.textContent = "The server did not answer.";
    return;
  }
  if (r.status === 204) {
    location.assign("/");
  } else if (r.status === 429) {
    msg.textContent = "Too many failed attempts. Try again in a few minutes.";
  } else {
    msg.textContent = "Wrong user name or password.";
  }
});
