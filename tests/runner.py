from django.test.runner import DiscoverRunner


class ProjectTestRunner(DiscoverRunner):
    def build_suite(self, test_labels=None, **kwargs):
        return super().build_suite(test_labels or ['tests'], **kwargs)
