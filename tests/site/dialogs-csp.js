document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("alert-btn").addEventListener("click", () => alert("Strict page alert"));
  document.getElementById("confirm-btn").addEventListener("click", () => {
    document.getElementById("out").textContent = "confirm:" + confirm("Strict confirm?");
  });
});
