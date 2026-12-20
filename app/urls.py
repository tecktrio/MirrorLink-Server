"""
URL configuration for mirrorlink_server project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path
from .views import Administrator, Mirror, MirrorStreamView
from .billing import Billing, RazorpayWebhook, BigBurryWebhook
from .superadmin import Superadmin
from .freestreamer import list_public_categories
from .enquiries import SubmitEnquiry
from .google_mobile_login import begin_mobile_google, finish_mobile_google

urlpatterns = [
    path('Administrator', Administrator.as_view()),
    path('GoogleMobileBegin', begin_mobile_google),
    path('GoogleMobileCallback', finish_mobile_google),
    path('Mirror', Mirror.as_view()),
    path('FreeStreamer/categories', list_public_categories),
    path('MirrorStream', MirrorStreamView.as_view()),
    path('Billing', Billing.as_view()),
    path('Superadmin', Superadmin.as_view()),
    path('Enquiries', SubmitEnquiry.as_view()),
    path('BigBurryWebhook', BigBurryWebhook.as_view()),
    path('RazorpayWebhook', RazorpayWebhook.as_view()),
]
