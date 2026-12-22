// Comportamiento mínimo del cliente. Todo lo demás es HTML + HTMX.

// 1) Descarta mensajes SSE ya mostrados. Si HTMX reabre el stream (por
//    ejemplo, después de un corte), el servidor reenvía desde `after=`; cada
//    elemento recuerda el último id que insertó y saltea los repetidos.
document.addEventListener("htmx:sseBeforeMessage", (event) => {
  const target = event.target;
  const id = Number(event.detail.lastEventId);
  if (!target || !id) return;
  const last = Number(target.dataset.sseAfter || 0);
  if (id <= last) {
    event.preventDefault();
    return;
  }
  target.dataset.sseAfter = String(id);
});

// 2) Cuando el run termina, el servidor manda `event: close`. Se recarga la
//    página una vez para mostrar los datos finales (fecha de fin, error).
document.addEventListener("htmx:sseClose", (event) => {
  if (event.detail && event.detail.type === "message") {
    window.location.reload();
  }
});

// 3) Botones "Copiar" (por ejemplo, el link de invitación).
document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-copy]");
  if (!button) return;
  const input = document.querySelector(button.dataset.copy);
  if (!input) return;
  navigator.clipboard.writeText(input.value).then(() => {
    button.textContent = "Copiado";
  });
});
