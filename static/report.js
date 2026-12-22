(() => {
  const button = document.querySelector(".refresh-button");
  if (button) {
    button.form.addEventListener("submit", () => {
      button.disabled = true;
      button.textContent = "Checking data…";
    });
    window.addEventListener("pageshow", () => {
      button.disabled = false;
      button.textContent = "Refresh report";
    });
  }
  const source = document.getElementById("scenario-data");
  if (!source) return;
  const matrix = JSON.parse(source.textContent);
  const price = document.getElementById("price-shift");
  const earnings = document.getElementById("earnings-shift");
  function display() {
    const result = matrix[price.value][earnings.value];
    document.getElementById("case-total").textContent = result ? result.combined + "/200" : "Unrated";
    document.getElementById("case-screen").textContent = !result ? "Enterprise value is zero or negative" :
      result.match ? "Passes both thresholds" : "Below the screen";
    document.getElementById("case-opportunity").textContent = result ? "Opportunity " + result.opportunity + "/100" : "";
  }
  for (const select of [price, earnings]) select.addEventListener("change", display);
  window.addEventListener("pageshow", display);
  display();
})();
