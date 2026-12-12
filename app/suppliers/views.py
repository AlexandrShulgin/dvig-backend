from django import forms
from django.views.generic import TemplateView
from django.core.exceptions import PermissionDenied

from project.unfold import can_search_suppliers
from suppliers.search import search_suppliers

from unfold.views import UnfoldSiteViewMixin


class SupplierSearchForm(forms.Form):
    query = forms.CharField(label='OEM или артикул', min_length=2, max_length=64, strip=True)
    sort = forms.ChoiceField(
        label='Сортировка',
        required=False,
        choices=(
            ('default', 'Сначала искомый OEM'),
            ('delivery', 'По сроку доставки'),
            ('price', 'По цене'),
        ),
    )


class SupplierSearchView(UnfoldSiteViewMixin, TemplateView):
    title = 'Поиск запчастей у поставщиков'
    permission_required = ()
    template_name = 'admin/suppliers/search.html'

    def dispatch(self, request, *args, **kwargs):
        if not can_search_suppliers(request):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = SupplierSearchForm(self.request.GET or None)
        context['form'] = form
        context['sort_choices'] = form.fields['sort'].choices
        context['current_sort'] = form['sort'].value() or 'default'
        if form.is_valid():
            context.update(
                search_suppliers(
                    form.cleaned_data['query'],
                    sort_by=form.cleaned_data['sort'] or 'default',
                )
            )
            context['searched'] = True
        return context
