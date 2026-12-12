"""
[fork: hosting] View glue for the hosting-aware object tabs.

The "Applications" tabs on Device, VirtualMachine and Cluster use
``HostingTabMixin`` / ``HostingViewTab``. Everything here is a no-op when the
``hosting_view`` plugin setting is False: the upstream rows, table, badge and
visibility are kept. The resolving logic lives in ``hosting.py``.
"""
from utilities.views import ViewTab
from virtualization.models import VirtualMachine

from . import hosting, tables

__all__ = ('HostingTabMixin', 'HostingViewTab')


class HostingViewTab(ViewTab):
    """
    ``ViewTab`` with two hosting options:

    - ``hosting_only``: never shown when ``hosting_view`` is off
    - ``hosting_visible(obj)``: with ``hosting_view`` on, show the tab even
      when ``hide_if_empty`` would hide it (e.g. guests without applications)
    """

    def __init__(self, *args, hosting_only=False, hosting_visible=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.hosting_only = hosting_only
        self.hosting_visible = hosting_visible

    def render(self, instance):
        if not hosting.hosting_view_enabled():
            return None if self.hosting_only else super().render(instance)
        attrs = super().render(instance)
        if attrs is None and self.hosting_visible is not None and self.hosting_visible(instance):
            attrs = {'label': self.label, 'badge': self._get_badge_value(instance), 'weight': self.weight}
        return attrs


class HostingTabMixin:
    """
    Mixin for an ``ObjectChildrenView`` listing ApplicationDeployments.
    The view's ``get_children`` / ``get_extra_context`` call
    ``hosting_get_children`` / ``hosting_extra_context`` when
    ``hosting_view`` is on. Then:

    - ``hosting_children(parent)`` (if defined) gives the children,
      restricted to the deployments the user may view
    - ``hosting_table`` (if set) replaces the table; its rows are resolved in
      bulk with ``hosting.deployment_rows`` (current page only)
    - ``hosting_guests(parent)`` (if defined): VMs of which those without any
      application are listed below the table (``hosting_guests_table``)
    - ``hosting_show_placement``: the parent VM's own placement (VM tab)
    """
    hosting_table = None
    hosting_show_placement = False

    def hosting_get_children(self, request, parent):
        # ``host`` prefetched: ApplicationDeployment.__str__ (row actions) reads it
        return self.hosting_children(parent).restrict(request.user, 'view').select_related(
            'application', 'host_type',
        ).prefetch_related('host')

    def get_table(self, data, request, bulk_actions=True):
        if not (hosting.hosting_view_enabled() and self.hosting_table):
            return super().get_table(data, request, bulk_actions)
        self.table = self.hosting_table
        table = super().get_table(data, request, bulk_actions)
        page = getattr(table, 'page', None)
        records = [row.record for row in page.object_list] if page is not None else data
        table.hosting_rows = hosting.deployment_rows(records)
        return table

    def hosting_extra_context(self, request, instance):
        """Extra template context (empty when ``hosting_view`` is off)."""
        if not hosting.hosting_view_enabled():
            return {}
        context = {'hosting_view': True}
        if hasattr(self, 'hosting_guests'):
            guests = hosting.guests_without_applications(self.hosting_guests(instance).restrict(request.user, 'view'))
            entries = hosting.guest_entries(guests)
            if entries:
                guests_table = tables.HostingGuestTable([entry['object'] for entry in entries.values()])
                guests_table.hosting_rows = entries
                context['hosting_guests_table'] = guests_table
        if self.hosting_show_placement:
            entries = hosting.guest_entries(VirtualMachine.objects.filter(pk=instance.pk))
            context['hosting_placement'] = entries.get(instance.pk)
        return context
