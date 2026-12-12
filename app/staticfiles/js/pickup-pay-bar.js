(() => {
    const form = document.getElementById('pickup-payment-form');
    const payButton = form.querySelector('button[type="submit"]');
    const error = form.querySelector('[role="alert"]');
    if (error) error.focus();

    if (!('IntersectionObserver' in window)) return;

    const bar = document.getElementById('pickup-pay-bar');
    const observer = new IntersectionObserver(([entry]) => {
        bar.hidden = entry.isIntersecting;
        document.body.classList.toggle('pickup-pay-bar-visible', !bar.hidden);
    });
    observer.observe(payButton);
})();
