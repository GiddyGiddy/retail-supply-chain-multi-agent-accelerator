table 50000 "ASN Shipment Allocation"
{
    Caption = 'ASN Shipment Allocation';
    DataClassification = CustomerContent;

    fields
    {
        field(1; "Entry No."; Integer)
        {
            Caption = 'Entry No.';
            AutoIncrement = true;
        }
        field(2; "Source System"; Code[20])
        {
            Caption = 'Source System';
            NotBlank = true;
        }
        field(3; "Source Record ID"; Text[100])
        {
            Caption = 'Source Record ID';
            NotBlank = true;
        }
        field(4; Revision; Integer)
        {
            Caption = 'Revision';
            MinValue = 1;
        }
        field(5; Status; Enum "ASN Allocation Status")
        {
            Caption = 'Status';
        }
        field(6; "Purchase Order No."; Code[20])
        {
            Caption = 'Purchase Order No.';
            NotBlank = true;
            TableRelation = "Purchase Header"."No." where("Document Type" = const(Order));
        }
        field(7; "Purchase Line No."; Integer)
        {
            Caption = 'Purchase Line No.';
            MinValue = 1;
        }
        field(8; "Item No."; Code[20])
        {
            Caption = 'Item No.';
            NotBlank = true;
            TableRelation = Item;
        }
        field(9; "Variant Code"; Code[10])
        {
            Caption = 'Variant Code';
        }
        field(10; "Unit of Measure Code"; Code[10])
        {
            Caption = 'Unit of Measure Code';
            NotBlank = true;
            TableRelation = "Unit of Measure";
        }
        field(11; "Shipped Quantity"; Decimal)
        {
            Caption = 'Shipped Quantity';
            DecimalPlaces = 0 : 5;
            MinValue = 0;
        }
        field(12; "Shipment Provider"; Code[20])
        {
            Caption = 'Shipment Provider';
            NotBlank = true;
        }
        field(16; "Shipment Reference"; Text[100])
        {
            Caption = 'Shipment Reference';
            NotBlank = true;
        }
        field(13; "Container No."; Text[50])
        {
            Caption = 'Container No.';
        }
        field(14; "Source Document Reference"; Text[100])
        {
            Caption = 'Source Document Reference';
            NotBlank = true;
        }
        field(15; "Observed At"; DateTime)
        {
            Caption = 'Observed At';
        }
    }

    keys
    {
        key(PK; "Entry No.")
        {
            Clustered = true;
        }
        key(SourceRevision; "Source System", "Source Record ID", Revision)
        {
            Unique = true;
        }
        key(PurchaseLine; "Purchase Order No.", "Purchase Line No.")
        {
        }
        key(Shipment; "Shipment Provider", "Shipment Reference")
        {
        }
    }
}
