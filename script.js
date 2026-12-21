/* ============================================================
   Land Checker Bot — page scripts
   ------------------------------------------------------------
   TO GO LIVE: set BOT_ENDPOINT below to your checker API
   (the URL that runs the land dispute search and returns JSON).
   While it is empty, the form runs in demo mode.
   ============================================================ */
const BOT_ENDPOINT = ""; // e.g. "https://your-api.example.com/api/check"

/* ----- Mobile nav ----- */
const navToggle = document.getElementById("navToggle");
const navLinks = document.getElementById("navLinks");

navToggle.addEventListener("click", () => {
  const open = navLinks.classList.toggle("open");
  navToggle.setAttribute("aria-expanded", String(open));
});

/* ----- Reveal on scroll ----- */
const revealEls = document.querySelectorAll(".reveal");
if ("IntersectionObserver" in window) {
  const io = new IntersectionObserver(
    (entries) => {
      entries.forEach((e) => {
        if (e.isIntersecting) {
          e.target.classList.add("visible");
          io.unobserve(e.target);
        }
      });
    },
    { threshold: 0.12 }
  );
  revealEls.forEach((el) => io.observe(el));
} else {
  revealEls.forEach((el) => el.classList.add("visible"));
}

/* ----- Footer year ----- */
document.getElementById("year").textContent = new Date().getFullYear();

/* ----- Checker form ----- */
const form = document.getElementById("checkerForm");
const checkBtn = document.getElementById("checkBtn");
const formNote = document.getElementById("formNote");
const resultBox = document.getElementById("resultBox");

const ICON_SEARCH = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><line x1="16.5" y1="16.5" x2="21" y2="21"/><line x1="8.5" y1="11" x2="13.5" y2="11"/></svg>`;
const ICON_OK = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>`;
const ICON_ALERT = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>`;
const ICON_ERROR = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>`;

function setLoading() {
  resultBox.className = "result result--empty";
  resultBox.innerHTML = `
    <div class="spinner" aria-hidden="true"></div>
    <h4>Searching official records…</h4>
    <p>This usually takes less than a minute. Please keep this page open.</p>`;
}

function showResult({ type, badge, title, text, meta }) {
  const icons = { ok: ICON_OK, alert: ICON_ALERT, error: ICON_ERROR, empty: ICON_SEARCH };
  const metaHtml = meta
    ? `<ul class="result__meta">${meta
        .map((m) => `<li><strong>${m[0]}:</strong> ${m[1]}</li>`)
        .join("")}</ul>`
    : "";
  resultBox.className = `result result--${type}`;
  resultBox.innerHTML = `
    <div class="result__icon" aria-hidden="true">${icons[type] || icons.empty}</div>
    ${badge ? `<span class="result__badge result__badge--${type === "ok" ? "ok" : "alert"}">${badge}</span>` : ""}
    <h4>${title}</h4>
    <p>${text}</p>
    ${metaHtml}`;
}

function validate(form) {
  let valid = true;
  form.querySelectorAll("[required]").forEach((field) => {
    const empty =
      field.type === "checkbox" ? !field.checked : !String(field.value).trim();
    const badEmail =
      field.type === "email" &&
      field.value &&
      !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(field.value);
    if (empty || badEmail) {
      valid = false;
      if (field.type !== "checkbox") field.classList.add("invalid");
    } else {
      field.classList.remove("invalid");
    }
  });
  return valid;
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  formNote.textContent = "";
  formNote.classList.remove("error");

  if (!validate(form)) {
    formNote.textContent = "Please complete the required fields correctly.";
    formNote.classList.add("error");
    return;
  }

  const data = Object.fromEntries(new FormData(form).entries());
  delete data.consent;

  checkBtn.disabled = true;
  checkBtn.textContent = "Checking…";
  setLoading();

  try {
    if (BOT_ENDPOINT) {
      /* ---- Live mode: call your checker API ----
         Expected JSON shape (adjust to match your backend):
         { "status": "clear" | "dispute" | "error",
           "message": "...",
           "parcel": "...", "county": "...", "checked": "..." } */
      const res = await fetch(BOT_ENDPOINT, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data),
      });
      if (!res.ok) throw new Error("Request failed");
      const json = await res.json();

      const meta = [
        ["Parcel", json.parcel || data.parcel],
        ["County", json.county || data.county],
        ["Checked", json.checked || new Date().toLocaleDateString("en-KE")],
      ];

      if (json.status === "clear") {
        showResult({
          type: "ok",
          badge: "No dispute found",
          title: `SUCCESS — Parcel ${data.parcel} is clear`,
          text: json.message || "Our search of official records found no registered legal disputes against this parcel.",
          meta,
        });
      } else if (json.status === "dispute") {
        showResult({
          type: "alert",
          badge: "Dispute recorded",
          title: "A legal dispute was found",
          text: json.message || "Official records show a dispute on this parcel. We recommend professional legal advice before proceeding.",
          meta,
        });
      } else {
        showResult({
          type: "error",
          title: "Check could not be completed",
          text: json.message || "Please try again or contact us for assistance.",
        });
      }
    } else {
      /* ---- Demo mode: no BOT_ENDPOINT configured yet ---- */
      await new Promise((r) => setTimeout(r, 1400));
      showResult({
        type: "error",
        title: "Demo mode",
        text:
          "Your checker is not connected yet. Open <strong>script.js</strong> and set " +
          "<strong>BOT_ENDPOINT</strong> to your land-check API URL to start returning live results.",
        meta: [
          ["Parcel", data.parcel],
          ["County", data.county],
          ["Requested", new Date().toLocaleDateString("en-KE")],
        ],
      });
      formNote.textContent = "Form is working — connect your bot endpoint to go live.";
    }
  } catch (err) {
    showResult({
      type: "error",
      title: "Something went wrong",
      text: "We could not complete the check right now. Please try again in a moment or contact us.",
    });
    formNote.textContent = "Check failed — please try again.";
    formNote.classList.add("error");
  } finally {
    checkBtn.disabled = false;
    checkBtn.textContent = "Run land check";
  }
});

/* Clear invalid state as the user types */
form.querySelectorAll("input, select").forEach((field) => {
  field.addEventListener("input", () => field.classList.remove("invalid"));
});
