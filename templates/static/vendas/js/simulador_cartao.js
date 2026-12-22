(() => {
    const simulator = document.getElementById('simulador-cartao');
    if (!simulator) return;

    const amount = document.getElementById('simulador-valor');
    const brand = document.getElementById('simulador-bandeira');
    const mode = document.getElementById('simulador-modalidade');
    const policy = document.getElementById('simulador-politica');
    const calculate = document.getElementById('simulador-calcular');
    const result = document.getElementById('simulador-resultado');
    const error = document.getElementById('simulador-erro');
    const csrf = simulator.closest('form').querySelector('[name="csrfmiddlewaretoken"]');
    const currency = new Intl.NumberFormat('pt-BR', {style: 'currency', currency: 'BRL'});
    let revision = 0;

    function clearResult() {
        revision += 1;
        result.hidden = true;
        error.hidden = true;
    }

    async function update() {
        clearResult();
        const current = revision;
        const debit = mode.value === 'debito';
        const body = new URLSearchParams({
            valor: amount.value,
            bandeira: brand.value,
            modalidade: debit ? 'debito' : 'credito',
            parcelas: debit ? '1' : mode.value,
            politica: policy.value,
        });
        try {
            const response = await fetch(simulator.dataset.url, {
                method: 'POST', headers: {'X-CSRFToken': csrf.value}, body,
            });
            const quote = await response.json();
            if (!response.ok) throw new Error(quote.erro || 'Não foi possível calcular a taxa.');
            if (current !== revision) return;
            const money = value => currency.format(Number(value));
            const fields = {
                taxa: (quote.taxa_pontos_base / 100).toLocaleString('pt-BR', {minimumFractionDigits: 2})
                    + '% · ' + money(quote.taxa_estimada),
                acrescimo: money(quote.acrescimo),
                bruto: money(quote.bruto),
                parcelas: quote.parcelas.map(money).join(' + '),
                liquido: money(quote.liquido_estimado),
            };
            for (const [field, value] of Object.entries(fields)) {
                result.querySelector('[data-simular="' + field + '"]').textContent = value;
            }
            result.hidden = false;
        } catch (failure) {
            if (current !== revision) return;
            error.textContent = failure instanceof SyntaxError
                ? 'Não foi possível calcular a taxa. Confira se a sessão está ativa.'
                : failure.message;
            error.hidden = false;
        }
    }

    simulator.addEventListener('input', clearResult);
    simulator.addEventListener('change', clearResult);
    calculate.addEventListener('click', update);
    simulator.addEventListener('keydown', event => {
        if (event.target === amount && event.key === 'Enter') {
            event.preventDefault();
            update();
        }
    });
})();
