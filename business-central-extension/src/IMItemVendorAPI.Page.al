page 50014 "IM Item Vendor API"
{
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Item Vendor';
    EntitySetCaption = 'Item Vendors';
    EntityName = 'itemVendor';
    EntitySetName = 'itemVendors';
    ODataKeyFields = SystemId;
    SourceTable = "Item Vendor";
    SourceTableView = where("Variant Code" = const(''));
    Editable = false;
    InsertAllowed = false;
    ModifyAllowed = false;
    DeleteAllowed = false;
    Extensible = false;

    layout
    {
        area(Content)
        {
            repeater(Group)
            {
                field(id; Rec.SystemId)
                {
                    Caption = 'Id';
                }
                field(itemNumber; Rec."Item No.")
                {
                    Caption = 'Item Number';
                }
                field(vendorNumber; Rec."Vendor No.")
                {
                    Caption = 'Vendor Number';
                }
                field(leadTimeDays; LeadTimeDays)
                {
                    Caption = 'Lead Time Days';
                }
                field(blocked; VendorBlocked)
                {
                    Caption = 'Vendor Blocked';
                }
            }
        }
    }

    var
        LeadTimeDays: Integer;
        VendorBlocked: Boolean;

    trigger OnAfterGetRecord()
    var
        Item: Record Item;
        Vendor: Record Vendor;
        LeadTime: DateFormula;
    begin
        LeadTimeDays := -1;
        VendorBlocked := true;
        if not Vendor.Get(Rec."Vendor No.") then
            exit;
        VendorBlocked := Vendor.Blocked <> Vendor.Blocked::" ";

        // Same precedence BC uses without stockkeeping units: item vendor, item, then vendor.
        LeadTime := Rec."Lead Time Calculation";
        if (Format(LeadTime) = '') and Item.Get(Rec."Item No.") then
            LeadTime := Item."Lead Time Calculation";
        if Format(LeadTime) = '' then
            LeadTime := Vendor."Lead Time Calculation";
        if Format(LeadTime) <> '' then
            LeadTimeDays := CalcDate(LeadTime, Today()) - Today();
    end;
}
