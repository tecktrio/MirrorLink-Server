"""Public product enquiry intake and Superadmin listing."""
from datetime import datetime, timezone

from pymongo import DESCENDING
from rest_framework import serializers
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from .models import enquiries_collection


class EnquirySerializer(serializers.Serializer):
    products = serializers.ListField(
        child=serializers.ChoiceField(choices=('screenpilot', 'servunio')),
        min_length=1,
        max_length=2,
    )
    category = serializers.CharField(max_length=150)
    email = serializers.EmailField(max_length=254)
    whatsapp = serializers.CharField(max_length=35, required=False, allow_blank=True)
    website = serializers.URLField(max_length=250, required=False, allow_blank=True)
    screens = serializers.IntegerField(min_value=1, max_value=2_147_483_647, required=False)
    sameContent = serializers.ChoiceField(choices=('Yes', 'No', 'Not sure yet'), required=False)
    manageContent = serializers.ChoiceField(choices=('Yes', 'No', 'Not sure yet'), required=False)
    screenRequirements = serializers.CharField(max_length=1000, required=False, allow_blank=True)
    aiRequirements = serializers.CharField(max_length=1500, required=False)
    integrations = serializers.CharField(max_length=250, required=False, allow_blank=True)

    def validate(self, data):
        products = data['products']
        if len(set(products)) != len(products):
            raise serializers.ValidationError({'products': 'Select each product once.'})

        for product, required, optional in (
            ('screenpilot', ('screens', 'sameContent'), ('manageContent', 'screenRequirements')),
            ('servunio', ('aiRequirements',), ('integrations',)),
        ):
            if product in products:
                missing = {field: 'This field is required.' for field in required if field not in data}
                if missing:
                    raise serializers.ValidationError(missing)
            else:
                for field in required + optional:
                    data.pop(field, None)

        return data


class EnquiryThrottle(AnonRateThrottle):
    scope = 'enquiry'
    rate = '10/hour'


class SubmitEnquiry(APIView):
    authentication_classes = []
    permission_classes = []
    parser_classes = [JSONParser]
    throttle_classes = [EnquiryThrottle]

    def post(self, request):
        serializer = EnquirySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        enquiries_collection.insert_one({
            **serializer.validated_data,
            'created_at': datetime.now(timezone.utc),
        })
        return Response({'status_code': 201, 'status_text': 'Enquiry submitted.'}, status=201)


class EnquiryPageSerializer(serializers.Serializer):
    page = serializers.IntegerField(min_value=1, max_value=100000, default=1)


def list_enquiries(request):
    serializer = EnquiryPageSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    page = serializer.validated_data['page']
    page_size = 25
    docs = list(enquiries_collection.find().sort('_id', DESCENDING)
                .skip((page - 1) * page_size).limit(page_size + 1))
    for doc in docs:
        doc['_id'] = str(doc['_id'])
        doc['created_at'] = doc['created_at'].replace(tzinfo=timezone.utc).isoformat()
    return Response({
        'status_code': 200,
        'status_text': 'ok',
        'enquiries': docs[:page_size],
        'has_more': len(docs) > page_size,
    })
