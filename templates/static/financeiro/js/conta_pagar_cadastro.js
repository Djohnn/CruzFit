const frequency = document.getElementById('id_recorrente');
const contractEnd = document.getElementById('id_fim_contrato');
const dueDate = document.getElementById('id_vencimento');
const payableForm = frequency.closest('form');
const payableSubmit = payableForm.querySelector('[data-payable-submit]');
const preview = document.getElementById('schedule-preview');

function updateFrequency() {
    const recurring = frequency.value === 'mensal';
    document.getElementById('contract-end').hidden = !recurring;
    contractEnd.disabled = !recurring;
    contractEnd.required = recurring;
    dueDate.labels[0].textContent = recurring ? 'Primeiro vencimento' : 'Vencimento';
    contractEnd.min = dueDate.value;
    if (payableSubmit.value !== 'confirmar_recorrencia') {
        payableSubmit.textContent = recurring ? 'Revisar vencimentos' : 'Confirmar operação';
    }
}

payableForm.addEventListener('input', () => {
    if (preview) preview.hidden = true;
    payableSubmit.value = 'salvar';
    updateFrequency();
});
updateFrequency();

const categoryDialog = document.querySelector('.finance-category-dialog');
const categoryForm = document.getElementById('category-form');
const openCategory = document.querySelector('[data-open-category]');
const categorySelect = document.getElementById('id_categoria');
const categoryError = categoryForm.querySelector('[role="alert"]');
const categorySubmit = categoryForm.querySelector('[type="submit"]');

openCategory.addEventListener('click', () => {
    categoryError.hidden = true;
    categoryDialog.showModal();
});
categoryDialog.querySelector('[data-close-category]').addEventListener('click', () => categoryDialog.close());
categoryDialog.addEventListener('close', () => openCategory.focus());

categoryForm.addEventListener('submit', async event => {
    event.preventDefault();
    if (categorySubmit.disabled) return;
    categorySubmit.disabled = true;
    categoryError.hidden = true;
    try {
        const response = await fetch(categoryForm.action, {
            method: 'POST', body: new FormData(categoryForm),
            headers: {Accept: 'application/json'},
        });
        if (!(response.headers.get('Content-Type') || '').includes('application/json')) {
            throw new Error('Não foi possível salvar a categoria. Confira se a sessão está ativa.');
        }
        const data = await response.json();
        if (!response.ok) throw new Error(data.error);
        if (![...categorySelect.options].some(option => option.value === data.nome)) {
            categorySelect.add(new Option(data.nome, data.nome));
        }
        categorySelect.value = data.nome;
        categorySelect.dispatchEvent(new Event('input', {bubbles: true}));
        categoryForm.reset();
        categoryForm.elements.chave_idempotencia.value = data.proxima_chave;
        categoryDialog.close();
    } catch (error) {
        categoryError.textContent = error.message || 'Não foi possível salvar a categoria.';
        categoryError.hidden = false;
    } finally {
        categorySubmit.disabled = false;
    }
});
