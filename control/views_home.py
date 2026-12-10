from django.shortcuts import render
from django.urls import path

from .security import control_required


@control_required
def home(request):
    return render(request, "control/home.html", {})


urlpatterns = [path("", home, name="home")]
